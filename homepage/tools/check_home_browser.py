#!/usr/bin/env python3
"""Check the local homepage with Playwright; write home1216_*.png and a JSON report.

Start the server first: python3 -m http.server 8765 --directory homepage
No forms are submitted; the authentication handoff is intercepted with a fake response.
"""

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect


PAGES = ("/",)
LANGUAGES = ("ko", "en", "id")
PENDING = ("keunggulan", "berita", "cakupan", "prosedur",
           "auditor", "struktur", "halal-haram", "ketentuan-logo",
           "biaya", "regulasi", "layanan-kontak", "kegiatan")


def context_for(browser, width, language):
    context = browser.new_context(viewport={"width": width, "height": 900 if width > 500 else 844})
    context.add_init_script("""(() => {
      if (!localStorage.getItem('glhac-language')) localStorage.setItem('glhac-language', %s);
      sessionStorage.setItem('glhacIntroSeen', '1');
    })();""" % json.dumps(language))
    return context


def assert_no_pending(page):
    pending = page.locator('a[href]').evaluate_all("""(links, pending) => links.filter(a => {
      const u = new URL(a.href);
      return (u.origin === location.origin || /^(www\\.)?glhac\\.com$/.test(u.hostname))
        && pending.includes(u.pathname.split('/').filter(Boolean)[0]);
    }).map(a => a.outerHTML)""", list(PENDING))
    assert not pending, pending


def menu_check(page):
    burger = page.locator('#root header .mobile-toggle')
    menu = page.locator('#root header .menu')
    mobile = burger.is_visible()
    if mobile:
        burger.click()
        expect(burger).to_have_attribute('aria-expanded', 'true')
    expect(menu).to_be_visible()
    expect(menu).to_have_attribute('data-home-dropdowns', 'false')
    expect(menu.locator('[data-home-nav-group], .submenu, .home-sub-toggle')).to_have_count(0)
    for key, href in {'navAbout': '#about', 'navHalal': '#halal', 'navProcess': '#process',
                      'navServices': '#services', 'nav_contact': '#contact'}.items():
        link = menu.locator(f'a[data-i18n="{key}"]')
        expect(link).to_be_visible()
        expect(link).to_have_attribute('href', href)
    expect(menu.locator('[data-i18n="nav_news"], [data-kegiatan-menu]')).to_have_count(0)
    expect(menu.locator('[data-pre-assessment-menu]')).to_be_visible()
    expect(menu.locator('a[data-board]')).to_be_visible()
    assert_no_pending(page)
    if mobile:
        burger.focus()
        page.keyboard.press('Escape')
        expect(menu).not_to_be_visible()
        expect(burger).to_have_attribute('aria-expanded', 'false')
    else:
        page.locator('body').click(position={"x": 2, "y": 160})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), 'horizontal overflow'


def interaction_check(page, language):
    buttons = '.language-switcher'
    for target in LANGUAGES:
        page.locator(f'{buttons} button[data-lang="{target}"]').click()
        expect(page.locator('html')).to_have_attribute('lang', target)
        assert page.evaluate("localStorage.getItem('glhac-language')") == target
        assert_no_pending(page)
    page.locator(f'{buttons} button[data-lang="{language}"]').click()
    menu_check(page)
    expect(page.locator('[data-home-more="process_more"]:visible, [data-home-more="scope_more"]:visible')).to_have_count(0)
    expect(page.locator('[data-home-more][href]')).to_have_count(0)
    expect(page.locator('[data-pre-assessment-menu]')).to_have_attribute('href', 'https://pre.glhac.co.kr/')
    # Trigger lazy images before checking their load status and taking a screenshot.
    for img in page.locator('img[loading=lazy]').all():
        if img.is_visible():
            img.scroll_into_view_if_needed()
            expect(img).to_have_js_property('complete', True)
    broken = page.locator('img').evaluate_all("""imgs => imgs.filter(img =>
      img.getClientRects().length && getComputedStyle(img).visibility !== 'hidden'
      && img.complete && !img.naturalWidth).map(img => img.currentSrc || img.src)""")
    assert not broken, broken
    page.evaluate('window.scrollTo(0,0)')


def language_and_ref_check(browser, base):
    checks = 0
    for width in (1366, 390):
        for language in LANGUAGES:
            context = context_for(browser, width, language)
            try:
                page = context.new_page()
                page.goto(base + '/?preview=1', wait_until='load')
                page.locator(f'.language-switcher button[data-lang="{language}"]').click()
                page.reload(wait_until='load')
                expect(page.locator('html')).to_have_attribute('lang', language)
                assert page.evaluate("localStorage.getItem('glhac-language')") == language
                assert_no_pending(page)
                checks += 1
            finally:
                context.close()
    context = context_for(browser, 1366, 'en')
    try:
        page = context.new_page()
        page.goto(base + '/?ref=QA-123', wait_until='load')
        expect(page.locator('[data-pre-assessment-menu]')).to_have_attribute('href', 'https://pre.glhac.co.kr/')
        assert page.locator('[data-pre-assessment-menu]').get_attribute('data-handoff') == '1'
        for selector in ('#root header a[data-board]', 'a[data-i18n=heroConsultBtn]', '#root header a.apply'):
            assert 'ref=QA-123' in page.locator(selector).get_attribute('href'), selector
        page.goto(base + '/', wait_until='load')
        for selector in ('#root header a[data-board]', 'a[data-i18n=heroConsultBtn]', '#root header a.apply'):
            assert 'ref=' not in page.locator(selector).get_attribute('href'), selector
        requests = []

        def mock_handoff(route):
            requests.append(route.request.method)
            route.fulfill(status=200, content_type='application/json',
                          headers={'Access-Control-Allow-Origin': '*',
                                   'Access-Control-Allow-Methods': 'POST, OPTIONS',
                                   'Access-Control-Allow-Headers': 'authorization, content-type'},
                          body=json.dumps({'redirect': base + '/?handoff=browser-check'}))

        page.route('**/auth/handoff/issue', mock_handoff)
        page.evaluate("localStorage.setItem('glhac_home_token', 'browser-check-token')")
        page.locator('#root header a.apply').click()
        page.wait_for_url('**/?handoff=browser-check')
        assert requests.count('POST') == 1, requests
    finally:
        context.close()
    return checks


def run(base, screenshots):
    report = {'planned_cases': len(PAGES) * len(LANGUAGES) * 2, 'cases': [], 'environment_error': None,
              'language_transitions': 0, 'ref_and_mock_handoff_passed': False}
    screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as error:
            report['environment_error'] = str(error)
            return report
        try:
            for width in (1366, 390):
                for language in LANGUAGES:
                    for route in PAGES:
                        row = {'route': route, 'width': width, 'language': language,
                               'console_errors': [], 'page_errors': [], 'http_errors': [],
                               'request_failures': [], 'assertion_error': None, 'screenshot': None}
                        context = context_for(browser, width, language)
                        try:
                            page = context.new_page()
                            page.on('console', lambda msg: row['console_errors'].append(msg.text) if msg.type == 'error' else None)
                            page.on('pageerror', lambda error: row['page_errors'].append(str(error)))
                            page.on('response', lambda response: row['http_errors'].append([response.status, response.url]) if response.status >= 400 else None)
                            page.on('requestfailed', lambda request: row['request_failures'].append([request.url, request.failure]))
                            page.goto(base + route, wait_until='load')
                            expect(page.locator('html')).to_have_attribute('lang', language)
                            interaction_check(page, language)
                            name = f'home1216_{route.strip("/") or "home"}_{width}_{language}.png'
                            page.screenshot(path=str(screenshots / name), full_page=True)
                            row['screenshot'] = name
                        except Exception as error:
                            row['assertion_error'] = str(error)
                        finally:
                            context.close()
                        report['cases'].append(row)
                        print(f'{route} {width} {language}: ' + ('FAIL' if any(row[k] for k in ('console_errors', 'page_errors', 'http_errors', 'request_failures', 'assertion_error')) else 'PASS'), flush=True)
            try:
                report['language_transitions'] = language_and_ref_check(browser, base)
                report['ref_and_mock_handoff_passed'] = True
            except Exception as error:
                report['integration_error'] = str(error)
        finally:
            browser.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:8765')
    parser.add_argument('--screenshots', type=Path, default=Path('/private/tmp'))
    args = parser.parse_args()
    # The handoff check uses test credentials; never run it against production.
    if urlsplit(args.url).hostname not in ('127.0.0.1', 'localhost', '::1'):
        parser.error('--url must be a local preview server')
    report = run(args.url.rstrip('/'), args.screenshots)
    report_path = args.screenshots / 'home1216_browser_report.json'
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(report_path)
    if report['environment_error']:
        print('Browser unavailable: ' + report['environment_error'].splitlines()[0], file=sys.stderr)
        return 2
    failures = sum(any(row[k] for k in ('console_errors', 'page_errors', 'http_errors', 'request_failures', 'assertion_error')) for row in report['cases'])
    print(f'Cases: {len(report["cases"])}/{report["planned_cases"]}, failed: {failures}, language transitions: {report["language_transitions"]}/{len(LANGUAGES) * 2}')
    return int(bool(failures or report.get('integration_error')))


if __name__ == '__main__':
    sys.exit(main())
