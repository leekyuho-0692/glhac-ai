"""Publication boundaries and safe updates for the 2026-12-16 homepage package.

No network or browser required. Browser rendering has a separate Playwright check.
"""

import contextlib
import hashlib
from html.parser import HTMLParser
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urljoin, urlsplit


HOME = Path(__file__).resolve().parents[1]
REPO = HOME.parent
ARCHIVE = REPO / "docs/homepage_pending"
PUBLISHED = ("keunggulan", "struktur", "auditor", "kegiatan", "halal-haram", "regulasi",
             "prosedur", "biaya", "ketentuan-logo", "cakupan", "layanan-kontak", "berita")
spec = importlib.util.spec_from_file_location("apply_home_i18n", HOME / "tools/apply_home_i18n.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class PageParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.script_id = None
        self.json_blocks = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.elements.append((tag, attrs))
        if tag == "script" and attrs.get("type") == "application/json":
            self.script_id = attrs.get("id")

    def handle_endtag(self, tag):
        if tag == "script":
            self.script_id = None

    def handle_data(self, data):
        if self.script_id:
            self.json_blocks[self.script_id] = self.json_blocks.get(self.script_id, "") + data


class PublishedPageParser(HTMLParser):
    """Project publication-visible text, including closed accordions and tabs.

    Translations replace element text like glhac-sub.js; held descendants remain
    excluded unless preview is requested. Scripts and styles are never text.
    """

    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                 "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, html, language=None, preview=False):
        super().__init__()
        self.translations = json.loads(PageParser(html).json_blocks["i18n"])
        self.language = language
        self.preview = preview
        self.stack = []
        self.text = ""
        self.i18n_keys = set()
        self.news_count = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        suppressed = bool(self.stack and self.stack[-1][1])
        suppressed |= tag in ("head", "script", "style")
        suppressed |= attrs.get("data-publish") == "after-review"
        suppressed |= attrs.get("data-publish") == "hold" and not self.preview
        if not suppressed:
            if tag == "article" and "g-news-item" in attrs.get("class", "").split():
                self.news_count += 1
            key = attrs.get("data-i18n")
            if key:
                self.i18n_keys.add(key)
                if self.language:
                    self.text += self.translations[key][self.language]
                    suppressed = True
        if tag not in self.VOID_TAGS:
            self.stack.append((tag, suppressed))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.stack or not self.stack[-1][1]:
            self.text += data


def active_bundle():
    script = updater.ModuleParser((HOME / "index.html").read_text()).matches
    return HOME / script[0][2]


def public_documents():
    template = re.search(r'\bWf=`([\s\S]*?)`,zs=', active_bundle().read_text())
    if template is None:
        raise AssertionError("Home SPA template is missing")
    return [("/", (HOME / "index.html").read_text()),
            ("/board/", (HOME / "board/index.html").read_text()),
            ("/", template[1]),
            *[(f"/{page}/", (HOME / page / "index.html").read_text()) for page in PUBLISHED]]


class PublicationTest(unittest.TestCase):
    def test_all_twelve_pages_and_assets_are_published(self):
        self.assertEqual({p.relative_to(HOME).as_posix() for p in HOME.rglob("*.html")},
                         {"index.html", "board/index.html", *[f"{p}/index.html" for p in PUBLISHED]})
        self.assertEqual([p.name for p in ARCHIVE.iterdir()], ["README.md"])
        self.assertEqual((ARCHIVE / "README.md").read_text(), "전부 공개됨 2026-12-16\n")
        for directory, count in {"kegiatan": 10, "perusahaan": 5, "logo": 4, "prosedur": 18}.items():
            self.assertEqual(len(list((HOME / "img" / directory).iterdir())), count, directory)
        for name in ("glhac-sub.css", "glhac-sub.js"):
            self.assertTrue((HOME / "assets" / name).is_file(), name)
        self.assertIn("glhac-language", (HOME / "assets/glhac-sub.js").read_text())
        self.assertTrue((REPO / "docs/homepage_disabled/kegiatan/index.html").is_file())

    def test_pages_use_versioned_public_shared_assets_and_full_navigation(self):
        for page in PUBLISHED:
            parsed = PageParser((HOME / page / "index.html").read_text())
            scripts = [a["src"] for tag, a in parsed.elements if tag == "script" and "src" in a]
            styles = [a["href"] for tag, a in parsed.elements if tag == "link" and a.get("rel") == "stylesheet"]
            self.assertIn("/assets/glhac-sub.js?v=20261216-published", scripts)
            self.assertIn("/assets/glhac-sub.css?v=20261216-published", styles)
            links = {urlsplit(a["href"]).path for tag, a in parsed.elements if tag == "a" and "href" in a}
            self.assertTrue({f"/{p}/" for p in PUBLISHED}.issubset(links), page)

    def test_published_page_translations_have_all_three_languages(self):
        for page in PUBLISHED:
            parsed = PageParser((HOME / page / "index.html").read_text())
            data = json.loads(parsed.json_blocks["i18n"])
            for _, attrs in parsed.elements:
                for attribute in ("data-i18n", "data-i18n-alt"):
                    if attribute in attrs:
                        key = attrs[attribute]
                        for language in updater.LANGUAGES:
                            if key == "en_note" and language != "en":
                                # Supplied English-only fallback notice is intentionally blank in KO/ID.
                                self.assertEqual(data[key][language], "")
                                continue
                            self.assertTrue(data[key][language], (page, key, language))

    def test_every_local_asset_and_live_link_exists(self):
        for route, html in public_documents():
            for tag, attrs in PageParser(html).elements:
                if tag not in ("a", "img", "source", "script", "link", "video", "audio"):
                    continue
                for attribute, value in attrs.items():
                    if attribute not in ("href", "src", "srcset", "poster") and not attribute.startswith(("data-src-", "data-srcset-", "data-href-")):
                        continue
                    if not value:
                        continue
                    url = urlsplit(urljoin("https://local.test" + route, value))
                    if url.hostname != "local.test":
                        continue
                    path = HOME / url.path.lstrip("/")
                    if url.path.endswith("/"):
                        path /= "index.html"
                    self.assertTrue(path.is_file(), (route, attribute, value))

    def test_no_new_external_scripts(self):
        for page, html in public_documents():
            for tag, attrs in PageParser(html).elements:
                if tag == "script" and attrs.get("src"):
                    self.assertFalse(urlsplit(attrs["src"]).netloc, (page, attrs))

    def test_complete_allowlists_and_actual_js_url_policies(self):
        home = (HOME / "index.html").read_text()
        self.assertIn("const DROPDOWN_ENABLED = true;", home)
        self.assertIn("const PRE_ASSESSMENT_MENU_ENABLED = false;", home)
        self.assertNotIn("KEGIATAN_ENABLED", home)
        cases = {"/": True, "/#about": True, "#halal": True, "#process": True,
                 "#services": True, "#contact": True, "/board/?ref=A": True,
                 "https://pre.glhac.co.kr/": True, "https://glhac.co.kr/": True,
                 "/GLHAC_emblem.svg": True, "/not-approved/": False}
        for page in PUBLISHED:
            for route in (f"/{page}/", f"/{page}/?lang=en&preview=1&ref=QA-123", f"/{page}#section",
                          f"/{page}/index.html?preview=1", f"https://glhac.com/{page}/",
                          f"https://www.glhac.com/{page}/"):
                cases[route] = True
        for source in (home, (HOME / "assets/glhac-sub.js").read_text()):
            published = re.search(r"(?:const|var) PUBLISHED = (\[[^;]*\]);", source)[1]
            self.assertEqual(set(json.loads(published.replace("'", '"'))), {f"/{p}/" for p in PUBLISHED})
            policy = re.search(r"function allowed\(href\)\s*\{[\s\S]*?\n  \}", source)[0]
            code = ("const location={href:'https://local.test/',origin:'https://local.test'};"
                    + "const PUBLISHED=" + published + ";" + policy
                    + "const cases=" + json.dumps(cases) + ";"
                    + "for(const [url,want] of Object.entries(cases)){if(allowed(url)!==want)throw Error(url)}")
            subprocess.run(["node", "-e", code], check=True, capture_output=True, text=True)

    def test_service_inquiries_keep_root_board(self):
        parsed = PageParser((HOME / "cakupan/index.html").read_text())
        inquiries = [attrs for tag, attrs in parsed.elements if tag == "a" and attrs.get("data-board") == "1"]
        self.assertEqual(len(inquiries), 4)
        self.assertTrue(all(attrs["href"] == "/board/" for attrs in inquiries))

    def test_legacy_excel_files_are_archived(self):
        archive = REPO / "docs/homepage_disabled/excel_pages"
        for name in ("data/cakupan.json", "data/prosedur.json", "assets/certification-pages.css",
                     "assets/certification-pages.js", "tools/build_pages.py", "tests/test_build_pages.py"):
            self.assertFalse((HOME / name).exists(), name)
            self.assertTrue((archive / name).is_file(), name)
        self.assertEqual(len(list((archive / "prosedur/img").glob("*.png"))), 3)
        self.assertEqual(len(list((HOME / "img/prosedur").iterdir())), 18)

    def test_no_publication_holds_remain(self):
        for path in HOME.rglob("*.html"):
            parsed = PageParser(path.read_text())
            held = [attrs for _, attrs in parsed.elements if attrs.get("data-publish") == "hold"]
            self.assertEqual(held, [], path.relative_to(HOME))

    def test_headers_and_home_patch_have_no_pre_assessment_links(self):
        documents = [(route, header) for route, html in public_documents()
                     for header in re.findall(r"<header\b[\s\S]*?</header>", html)]
        patch = REPO / "docs/homepage_source/home-patch/01_home_nav.html"
        documents.append((str(patch.relative_to(REPO)), patch.read_text()))
        for route, html in documents:
            for tag, attrs in PageParser(html).elements:
                if tag != "a":
                    continue
                with self.subTest(route=route, link=attrs):
                    self.assertNotEqual(urlsplit(attrs.get("href", "")).hostname, "pre.glhac.co.kr")
                    self.assertNotEqual(attrs.get("data-i18n"), "nav_pre")
                    self.assertNotIn("data-pre-assessment-menu", attrs)


class PublishedCopyTest(unittest.TestCase):
    PROCEDURE_COPY = {
        "prosedur_41": {
            "ko": ("유효기간 만료 전 갱신 신청이 필요합니다.", "유효기간은 문의 바랍니다."),
            "en": ("Apply for renewal before the certificate expires.", "Please contact us for the validity period."),
            "id": ("Perpanjangan diajukan sebelum masa berlaku habis.", "Silakan hubungi kami untuk masa berlaku."),
        },
        "prosedur_117": {
            "ko": ("준비 서류 D를 현장에 비치하고, 생산·보관 구역에 할랄 포스터를 게시합니다.",
                   "포스터 원본은 GL HAC가 제공합니다."),
            "en": ("Keep group D documents on site and put up halal posters in production and storage areas.",
                   "GL HAC provides the original poster files."),
            "id": ("Siapkan dokumen kelompok D di lokasi dan pasang poster halal di area produksi dan gudang.",
                   "File asli poster disediakan oleh GL HAC."),
        },
        "prosedur_119": {
            "ko": ("서류 미비: GL HAC가 보완을 요청하면 기한 안에 다시 제출합니다.", "보완 기한은 문의 바랍니다."),
            "en": ("Incomplete documents: when GL HAC requests completion, resubmit within the deadline.",
                   "Please contact us for the deadline."),
            "id": ("Dokumen belum lengkap: GL HAC meminta kelengkapan, lalu pemohon mengirim ulang dokumen dalam batas waktu.",
                   "Silakan hubungi kami untuk batas waktunya."),
        },
        "prosedur_126": {
            "ko": ("유효기간 만료 전에 갱신을 신청합니다.", "사후심사는 문의 바랍니다."),
            "en": ("Apply for renewal before expiry.", "Please contact us about surveillance audits."),
            "id": ("Perpanjangan diajukan sebelum masa berlaku habis.", "Silakan hubungi kami mengenai audit pengawasan."),
        },
    }

    def test_news_views_have_no_confirmation_markers(self):
        for page in ("berita",):
            html = (HOME / page / "index.html").read_text()
            for language in (None, *updater.LANGUAGES):
                with self.subTest(page=page, language=language or "default HTML"):
                    public = PublishedPageParser(html, language)
                    self.assertNotRegex(public.text, r"\[확인|Konfirmasi|\[Confirm|\[Verify")

    def test_procedure_and_fee_views_have_no_confirmation_markers(self):
        for page in ("prosedur", "biaya"):
            html = (HOME / page / "index.html").read_text()
            for language in (None, *updater.LANGUAGES):
                for preview in (False, True):
                    with self.subTest(page=page, language=language or "default HTML", preview=preview):
                        public = PublishedPageParser(html, language, preview=preview)
                        self.assertNotRegex(public.text, r"확인 필요|\[확인|\[Confirm|\[Konfirmasi")

    def test_news_publishes_all_fifteen_cards_including_kml(self):
        html = (HOME / "berita/index.html").read_text()
        expected = {f"berita_{number}" for number in range(3, 18)}
        for language in (None, *updater.LANGUAGES):
            with self.subTest(language=language or "default HTML"):
                public = PublishedPageParser(html, language)
                preview = PublishedPageParser(html, language, preview=True)
                self.assertEqual(public.news_count, 15)
                self.assertEqual(preview.news_count, 15)
                self.assertEqual(public.i18n_keys & expected, expected)
                self.assertEqual(preview.i18n_keys & expected, expected)

    def test_procedure_publishes_guidance_and_placeholders_with_spacing(self):
        html = (HOME / "prosedur/index.html").read_text()
        for language in (None, *updater.LANGUAGES):
            public = PublishedPageParser(html, language)
            preview = PublishedPageParser(html, language, preview=True)
            self.assertEqual(public.text, preview.text)
            for key, translations in self.PROCEDURE_COPY.items():
                with self.subTest(key=key, language=language or "default HTML"):
                    normal, pending = translations[language or "ko"]
                    self.assertIn(key, public.i18n_keys)
                    self.assertIn(key + "_pending", public.i18n_keys)
                    self.assertIn(normal + " " + pending, public.text)

    def test_application_contact_placeholder_is_public(self):
        html = (HOME / "prosedur/index.html").read_text()
        expected = {"ko": "접수처: glhac@naver.com", "en": "Where to apply: glhac@naver.com",
                    "id": "Tempat pengajuan: glhac@naver.com"}
        for language in (None, *updater.LANGUAGES):
            with self.subTest(language=language or "default HTML"):
                public = PublishedPageParser(html, language)
                preview = PublishedPageParser(html, language, preview=True)
                self.assertIn("prosedur_7", public.i18n_keys)
                self.assertIn("prosedur_7", preview.i18n_keys)
                self.assertIn(expected[language or "ko"], public.text)
                self.assertIn(expected[language or "ko"], preview.text)


class BundleUpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "assets").mkdir()
        self.baseline = HOME / "assets/index-7d2af9de.js"
        shutil.copy2(self.baseline, self.root / "assets" / self.baseline.name)
        self.index = ('<!-- <script type="module" src="./assets/index-fake.js"></script> -->\n'
                      '<script type="module" crossorigin src="./assets/index-7d2af9de.js"></script>\n'
                      '<script id="glhac-kegiatan-menu">/* DOM adapter */</script>')
        (self.root / "index.html").write_text(self.index)

    def apply(self, dry_run=False, include_recommended=False):
        with contextlib.redirect_stdout(io.StringIO()):
            return updater.apply(updater.DEFAULT_PATCH, self.root, dry_run, include_recommended)

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob("*") if p.is_file()}

    def test_approved_copy_and_preserved_hero_law_content(self):
        target = self.apply()
        before = updater.locales(self.baseline.read_text())
        after = updater.locales(target.read_text())
        required, additions = updater.read_patch(updater.DEFAULT_PATCH)
        self.assertEqual(len(required), 19)
        self.assertIn("lawBtn", required)
        for language in updater.LANGUAGES:
            for key, value in required.items():
                self.assertEqual(after[language][0][key][2], value[language])
            for key in (*updater.RECOMMENDED, "lawBox"):
                self.assertEqual(before[language][0][key][2], after[language][0][key][2])
            self.assertEqual(after[language][0]["lawBox"][2].count("<li>"), 19)
            for key in updater.BUTTONS:
                self.assertEqual(after[language][0][key][2], additions[language][key])
        self.assertEqual((self.root / "assets" / self.baseline.name).read_bytes(), self.baseline.read_bytes())
        self.assertEqual(target.name, "index-" + hashlib.sha256(target.read_bytes()).hexdigest()[:8] + ".js")

    def test_dry_run_and_repeat_do_not_write(self):
        for include_recommended in (False, True):
            with self.subTest(include_recommended=include_recommended):
                before = self.snapshot()
                self.apply(dry_run=True, include_recommended=include_recommended)
                self.assertEqual(before, self.snapshot())
                self.apply(include_recommended=include_recommended)
                before = self.snapshot()
                self.apply(include_recommended=include_recommended)
                self.assertEqual(before, self.snapshot())

    def test_recommended_cli_option_applies_all_six_translations(self):
        result = subprocess.run([sys.executable, str(HOME / "tools/apply_home_i18n.py"),
                                 "--root", str(self.root), "--include-recommended"],
                                check=True, capture_output=True, text=True)
        self.assertIn("권장 2개", result.stdout)
        target = self.root / updater.ModuleParser((self.root / "index.html").read_text()).matches[0][2]
        before = updater.locales(self.baseline.read_text())
        after = updater.locales(target.read_text())
        replacements, _ = updater.read_patch(updater.DEFAULT_PATCH, include_recommended=True)
        self.assertEqual(len(replacements), 21)
        for language in updater.LANGUAGES:
            for key, value in replacements.items():
                self.assertEqual(after[language][0][key][2], value[language])
            for key in updater.RECOMMENDED:
                self.assertNotEqual(after[language][0][key][2], before[language][0][key][2])
            self.assertEqual(after[language][0]["lawBox"][2], before[language][0]["lawBox"][2])
        self.assertEqual((self.root / "assets" / self.baseline.name).read_bytes(), self.baseline.read_bytes())
        self.assertEqual(target.stem, "index-" + hashlib.sha256(target.read_bytes()).hexdigest()[:8])

    def test_default_run_keeps_previously_applied_recommended_copy(self):
        self.apply(include_recommended=True)
        before = self.snapshot()
        self.apply()
        self.assertEqual(before, self.snapshot())

    def test_unrecognized_bundle_aborts_before_writing(self):
        source = self.root / "assets" / self.baseline.name
        source.write_text(source.read_text().replace("en:{topbarIntro:", "fr:{topbarIntro:", 1))
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(before, self.snapshot())

    def test_hash_collision_does_not_replace_index_or_bundle(self):
        required, additions = updater.read_patch(updater.DEFAULT_PATCH)
        content = updater.replace_copy(self.baseline.read_text(), required, additions).encode()
        name = "index-" + hashlib.sha256(content).hexdigest()[:8] + ".js"
        (self.root / "assets" / name).write_text("existing unrelated content")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(before, self.snapshot())

    def test_current_bundle_matches_hash_and_approved_copy(self):
        bundle = active_bundle()
        self.assertEqual(bundle.stem, "index-" + hashlib.sha256(bundle.read_bytes()).hexdigest()[:8])
        fields = updater.locales(bundle.read_text())
        required, _ = updater.read_patch(updater.DEFAULT_PATCH, include_recommended=True)
        for language in updater.LANGUAGES:
            for key, value in required.items():
                self.assertEqual(fields[language][0][key][2], value[language])


if __name__ == "__main__":
    unittest.main()
