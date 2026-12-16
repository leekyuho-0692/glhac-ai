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


PAGES = ("/", "/keunggulan/", "/berita/", "/cakupan/", "/prosedur/")
LANGUAGES = ("ko", "en", "id")
PENDING = ("auditor", "struktur", "halal-haram", "ketentuan-logo",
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


def menu_check(page, home, width):
    prefix = '#root header' if home else '.g-head'
    burger = page.locator(prefix + (' .mobile-toggle' if home else ' .g-burger'))
    menu = page.locator(prefix + (' .menu' if home else ' .g-menu'))
    mobile = burger.is_visible()
    if mobile:
        burger.click()
        expect(burger).to_have_attribute('aria-expanded', 'true')
    expect(menu).to_be_visible()
    groups = menu.locator('[data-home-nav-group]' if home else '.g-item')
    expect(groups).to_have_count(5)
    for group in groups.all():
        toggle = group.locator('.home-sub-toggle' if home else '.g-sub-toggle')
        sub = group.locator('.submenu' if home else '.g-sub')
        if mobile:
            toggle.click()
        else:
            group.hover()
        expect(sub).to_be_visible()
        assert sub.locator('a[href]').count() > 0
        assert_no_pending(page)
        if mobile:
            toggle.click()
            expect(sub).not_to_be_visible()
        else:
            group.locator(':scope > a').focus()
            page.keyboard.press('ArrowDown')
            assert sub.evaluate('(s) => s.contains(document.activeElement)')
            page.keyboard.press('Escape')
            expect(sub).not_to_be_visible()
    if mobile:
        # Move focus away from a group so Escape closes the whole mobile menu.
        burger.focus()
        page.keyboard.press('Escape')
        expect(menu).not_to_be_visible()
        expect(burger).to_have_attribute('aria-expanded', 'false')
    else:
        page.locator('body').click(position={"x": 2, "y": 160})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), 'horizontal overflow'


def interaction_check(page, route, language, width):
    home = route == '/'
    buttons = '.language-switcher' if home else '.g-lang'
    for target in LANGUAGES:
        page.locator(f'{buttons} button[data-lang="{target}"]').click()
        expect(page.locator('html')).to_have_attribute('lang', target)
        assert page.evaluate("localStorage.getItem('glhac-language')") == target
        assert_no_pending(page)
    page.locator(f'{buttons} button[data-lang="{language}"]').click()
    menu_check(page, home, width)
    if home:
        expect(page.locator('[data-home-more="process_more"]')).to_have_count(1)
        expect(page.locator('[data-home-more="scope_more"]')).to_have_count(1)
        expect(page.locator('[data-pre-assessment-menu]')).to_have_attribute('href', 'https://pre.glhac.co.kr/')
        assert page.locator('[data-home-nav-group]').count() == 5, 'duplicate menu after language changes'
    if route in ('/prosedur/', '/berita/'):
        for tab in page.locator('[data-tab]').all():
            tab.click()
            expect(tab).to_have_attribute('aria-selected', 'true')
            panel = page.locator('[data-panel="' + tab.get_attribute('data-tab') + '"]')
            expect(panel).to_be_visible()
        page.locator('[data-tab]').first.click()
    if route == '/prosedur/':
        flow = page.locator('.g-flow picture img')
        expected = ('flow_mobile_' if width < 641 else 'flow_pc_') + language + '.svg'
        expect(flow).to_have_js_property('complete', True)
        assert flow.evaluate('(img) => img.currentSrc').endswith(expected)
        page.locator('input[name=dtype][value=brand]').check()
        assert page.locator('.g-doc[data-type=maker]:visible').count() == 0
        page.locator('input[name=dtype][value=all]').check()
        page.locator('#step-01 summary').click()
        expect(page.locator('#step-01')).to_have_attribute('open', '')
        page.locator('#step-01 summary').click()
    if route == '/cakupan/':
        expect(page.locator('a[data-board="1"]')).to_have_count(4)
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
                for route in PAGES[1:]:
                    page.goto(base + '/', wait_until='load')
                    page.locator(f'.language-switcher button[data-lang="{language}"]').click()
                    link = page.locator(f'#root header a[data-page-href="{route}"]').first
                    if page.locator('#root header .mobile-toggle').is_visible():
                        page.locator('#root header .mobile-toggle').click()
                        parent = link.locator('xpath=..')
                        if parent.get_attribute('class') == 'submenu':
                            parent.locator('xpath=..').locator('.home-sub-toggle').click()
                    elif not link.is_visible():
                        link.locator('xpath=../..').hover()
                    link.click()
                    expect(page.locator('html')).to_have_attribute('lang', language)
                    assert page.evaluate("localStorage.getItem('glhac-language')") == language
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
    report = {'planned_cases': 30, 'cases': [], 'environment_error': None,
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
                            interaction_check(page, route, language, width)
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
    print(f'Cases: {len(report["cases"])}/30, failed: {failures}, language transitions: {report["language_transitions"]}/24')
    return int(bool(failures or report.get('integration_error')))


if __name__ == '__main__':
    sys.exit(main())
