#!/usr/bin/env python3
"""Apply approved home copy and write a new immutable bundle (never overwrite).

python3 homepage/tools/apply_home_i18n.py [--include-recommended] [--patch path.json] [--dry-run]
Required replacements (including lawBtn) are always applied. Use
--include-recommended to also apply the approved heroDesc and heroConsultBtn copy.
The source JSON lives outside the deployment root in docs/homepage_source/home-patch.
"""

import argparse
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


LANGUAGES = ("ko", "en", "id")
RECOMMENDED = {"heroDesc", "heroConsultBtn"}
BUTTONS = {"process_more": "/prosedur/", "scope_more": "/cakupan/"}
DEFAULT_PATCH = Path(__file__).resolve().parents[2] / "docs/homepage_source/home-patch/03_home_i18n.json"
LOCALE_RE = re.compile(r"(?<![\w$])(ko|en|id):\{(?=topbarIntro:)")
PROPERTY_RE = re.compile(r"\s*([A-Za-z_$][\w$]*)\s*:\s*")
BUNDLE_RE = re.compile(r"\./assets/index-[A-Za-z0-9_-]+\.js")
SRC_RE = re.compile(r'''\s+src\s*=\s*(["'])(?P<src>[^"']+)\1''', re.I)
NAV_RE = re.compile(r'<script id="glhac-home-nav-i18n" type="application/json">.*?</script>', re.S)


def literal(value):
    return json.dumps(value, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def locales(bundle):
    """Read only the three flat string dictionaries; never execute bundle code."""
    result = {}
    decoder = json.JSONDecoder()
    for match in LOCALE_RE.finditer(bundle):
        language = match[1]
        if language in result:
            raise ValueError(f"중복 언어 사전: {language}")
        cursor = match.end()
        fields = {}
        while True:
            prop = PROPERTY_RE.match(bundle, cursor)
            if prop is None:
                raise ValueError(f"지원하지 않는 사전 구조: {language}, offset {cursor}")
            start = prop.end()
            value, end = decoder.raw_decode(bundle, start)
            if not isinstance(value, str) or prop[1] in fields:
                raise ValueError(f"중복 키 또는 문자열이 아닌 값: {language}.{prop[1]}")
            fields[prop[1]] = (start, end, value)
            cursor = end
            while bundle[cursor].isspace():
                cursor += 1
            if bundle[cursor] == "}":
                break
            if bundle[cursor] != ",":
                raise ValueError(f"잘못된 사전 구분자: {language}")
            cursor += 1
        result[language] = (fields, cursor)
    if set(result) != set(LANGUAGES):
        raise ValueError("ko/en/id 사전이 각각 정확히 1개 있어야 합니다.")
    return result


def read_patch(path, include_recommended=False):
    patch = json.loads(path.read_text(encoding="utf-8"))
    replacements = patch["replace_existing_keys"]
    if replacements["lawBtn"]["href"] != "/regulasi/":
        raise ValueError("승인된 법령 버튼 경로가 아닙니다.")
    priorities = {"필수", "권장"} if include_recommended else {"필수"}
    selected = {key: value for key, value in replacements.items()
                if value.get("priority") in priorities}
    additions = {}
    for language in LANGUAGES:
        additions[language] = dict(patch["new_keys"][language])
        for key, href in BUTTONS.items():
            entry = replacements[key]
            if entry["href"] != href:
                raise ValueError(f"승인된 버튼 경로가 아닙니다: {key}")
            additions[language][key] = entry[language]
        for key, value in {**{key: entry[language] for key, entry in selected.items()},
                           **additions[language]}.items():
            if (not re.fullmatch(r"[A-Za-z_$][\w$]*", key)
                    or not isinstance(value, str) or not value.strip()):
                raise ValueError(f"유효하지 않은 번역: {language}.{key}")
        if RECOMMENDED.intersection(additions[language]):
            raise ValueError("권장 문구는 new_keys 대신 replace_existing_keys에 넣어야 합니다.")
    return selected, additions


def replace_copy(bundle, replacements, additions):
    changes = []
    for language, (fields, closing) in locales(bundle).items():
        for key, entry in replacements.items():
            if key not in fields:
                raise ValueError(f"교체할 기존 키가 없습니다: {language}.{key}")
            start, end, _ = fields[key]
            changes.append((start, end, literal(entry[language])))
        new_fields = []
        for key, value in additions[language].items():
            if key in fields:
                # Existing navigation text belongs to the original bundle; the
                # DOM adapter uses the supplied menu labels. Refresh our buttons.
                if key in BUTTONS:
                    start, end, _ = fields[key]
                    changes.append((start, end, literal(value)))
            else:
                new_fields.append(f"{key}:{literal(value)}")
        if new_fields:
            changes.append((closing, closing, "," + ",".join(new_fields)))
    for start, end, value in sorted(changes, reverse=True):
        bundle = bundle[:start] + value + bundle[end:]
    return bundle


class ModuleParser(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=False)
        self.matches = []
        self.offsets = [0] + [m.end() for m in re.finditer("\n", html)]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        src = attr.get("src") or ""
        if tag != "script" or attr.get("type") != "module" or not BUNDLE_RE.fullmatch(src):
            return
        sources = list(SRC_RE.finditer(self.get_starttag_text()))
        if sum(key == "src" for key, _ in attrs) != 1 or len(sources) != 1:
            raise ValueError("번들 script의 src가 중복되거나 따옴표가 없습니다.")
        line, column = self.getpos()
        offset = self.offsets[line - 1] + column
        self.matches.append((offset + sources[0].start("src"), offset + sources[0].end("src"), src))


def replace_index(path, original, updated):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".apply-home-i18n-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        if path.read_bytes() != original:
            raise ValueError("index.html이 실행 중 변경되었습니다. 다시 실행하세요.")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def apply(patch_path, root, dry_run=False, include_recommended=False):
    replacements, additions = read_patch(patch_path, include_recommended)
    index_path = root / "index.html"
    original = index_path.read_bytes()
    index = original.decode("utf-8")
    scripts = ModuleParser(index).matches
    if len(scripts) != 1:
        raise ValueError(f"대상 모듈 script가 정확히 1개여야 합니다: {len(scripts)}")
    start, end, src = scripts[0]
    source = root / src
    source_bytes = source.read_bytes()
    bundle_bytes = replace_copy(source_bytes.decode("utf-8"), replacements, additions).encode("utf-8")
    digest = hashlib.sha256(bundle_bytes).hexdigest()[:8]
    new_src = f"./assets/index-{digest}.js"
    target = root / new_src
    index = index[:start] + new_src + index[end:]
    nav_json = literal(additions).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    nav_block = f'<script id="glhac-home-nav-i18n" type="application/json">{nav_json}</script>'
    if len(NAV_RE.findall(index)) > 1:
        raise ValueError("홈 메뉴 번역 블록이 중복되어 있습니다.")
    if NAV_RE.search(index):
        index = NAV_RE.sub(lambda _: nav_block, index)
    else:
        marker = '<script id="glhac-kegiatan-menu">'
        if index.count(marker) != 1:
            raise ValueError("glhac-kegiatan-menu 블록을 찾을 수 없습니다.")
        index = index.replace(marker, nav_block + "\n" + marker)
    updated = index.encode("utf-8")
    if target.exists() and target.read_bytes() != bundle_bytes:
        raise ValueError(f"기존 해시 번들의 내용이 다릅니다. 덮어쓰지 않습니다: {target.name}")
    if not dry_run:
        if index_path.read_bytes() != original or source.read_bytes() != source_bytes:
            raise ValueError("입력 파일이 실행 중 변경되었습니다. 다시 실행하세요.")
        if not target.exists():
            with target.open("xb") as handle:
                handle.write(bundle_bytes)
        if updated != original:
            replace_index(index_path, original, updated)
    required_count = sum(entry.get("priority") == "필수" for entry in replacements.values())
    recommended_count = sum(entry.get("priority") == "권장" for entry in replacements.values())
    print("[DRY RUN] 파일 쓰기 없음" if dry_run else "[OK] 홈 문구·메뉴 번역 반영")
    hero_status = "heroDesc·heroConsultBtn 반영" if include_recommended else "기존 heroDesc·heroConsultBtn 보존"
    print(f"필수 {required_count}개(lawBtn 포함) + 권장 {recommended_count}개 × 3개 언어; 상세 버튼 2개; {hero_status}")
    print(f"번들: {source.name} → {target.name}")
    if source_bytes == bundle_bytes and original == updated:
        print("변경 없음: 같은 번들을 재사용합니다.")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patch", type=Path, default=DEFAULT_PATCH)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-recommended", action="store_true",
                        help="권장 heroDesc·heroConsultBtn 문구도 KO/EN/ID에 반영")
    args = parser.parse_args()
    try:
        apply(args.patch, args.root.resolve(), args.dry_run, args.include_recommended)
    except (OSError, ValueError, KeyError, IndexError) as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
