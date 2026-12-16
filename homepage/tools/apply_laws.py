#!/usr/bin/env python3
"""Apply the public rows of the '법규' worksheet to the homepage's three law boxes.

Usage: python3 homepage/tools/apply_laws.py --xlsx /path/to/data.xlsx [--dry-run]
Requires openpyxl. The workbook and previous bundles are never modified.
"""

import argparse
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
from html import escape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


HEADERS = (
    "정렬", "구분(ID)", "구분(KO)", "약칭", "원명(ID, 게시용)", "한글명", "원문 URL", "공개",
)
GROUPS = {
    "Undang-Undang": "Law",
    "Peraturan Pemerintah": "Government Regulation",
    "Peraturan Presiden": "Presidential Regulation",
    "Peraturan BPJPH": "BPJPH Regulation",
    "Keputusan Kepala BPJPH": "Decree of the Head of BPJPH",
}
TITLES = {
    "ko": "인도네시아 할랄 관련 법령",
    "en": "Indonesian Halal Regulations",
    "id": "Peraturan Halal Indonesia",
}
LINK_LABELS = {"ko": "원문", "en": "View", "id": "Lihat"}
MONTHS_EN = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
MONTHS_ID = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)
HEADING_STYLE = "display:block;margin:12px 0 4px;font-weight:700;font-size:.92em;opacity:.85"
UPDATED_STYLE = "display:block;font-size:.8em;opacity:.7;margin:4px 0 8px"
LAW_BOX_RE = re.compile(r'(?<![\w$])lawBox\s*:\s*(?P<literal>"(?:\\[\s\S]|[^"\\\r\n])*")')
BUNDLE_SRC_RE = re.compile(r"\./assets/index-[A-Za-z0-9_-]+\.js")
SRC_ATTR_RE = re.compile(r'''\s+src\s*=\s*(["'])(?P<src>[^"']+)\1''', re.IGNORECASE)


def cell_text(value):
    return "" if value is None else str(value).strip()


def read_laws(xlsx):
    workbook = load_workbook(xlsx, read_only=True, data_only=True)
    try:
        if "법규" not in workbook.sheetnames:
            raise ValueError("엑셀에 '법규' 시트가 없습니다.")
        rows = workbook["법규"].iter_rows(values_only=True)
        notice = " ".join(cell_text(value) for value in next(rows, ()))
        headers = [cell_text(value) for value in next(rows, ())]
        for name in HEADERS:
            if headers.count(name) != 1:
                raise ValueError(f"2행 헤더 {name!r}가 정확히 1개 있어야 합니다.")
        columns = {name: headers.index(name) for name in HEADERS}
        laws = []
        group_labels = {}
        for row_number, values in enumerate(rows, start=3):
            row = {
                name: cell_text(values[column]) if column < len(values) else ""
                for name, column in columns.items()
            }
            if row["공개"] != "Y":
                continue
            try:
                order = Decimal(row["정렬"])
            except InvalidOperation:
                raise ValueError(f"{row_number}행: 정렬은 숫자여야 합니다.") from None
            if not order.is_finite():
                raise ValueError(f"{row_number}행: 정렬은 유한한 숫자여야 합니다.")
            group = row["구분(ID)"]
            if group not in GROUPS:
                raise ValueError(f"{row_number}행: 지원하지 않는 구분(ID) {group!r}")
            for name in ("구분(KO)", "약칭", "원명(ID, 게시용)", "한글명"):
                if not row[name]:
                    raise ValueError(f"{row_number}행: {name} 값이 비어 있습니다.")
            if group_labels.setdefault(group, row["구분(KO)"]) != row["구분(KO)"]:
                raise ValueError(f"{row_number}행: 같은 위계의 구분(KO)가 서로 다릅니다.")
            row["order"] = order
            laws.append(row)
        laws.sort(key=lambda row: row["order"])
    finally:
        workbook.close()

    updated = re.search(r"최종\s*갱신\s*:\s*(\d{4})년\s*(\d{1,2})월", notice)
    if updated:
        year, month = map(int, updated.groups())
        date(year, month, 1)  # Reject invalid months instead of publishing a false date.
    else:
        today = date.today()
        year, month = today.year, today.month
    return laws, year, month


def allowed_url(value):
    # Do not let urlsplit's control-character normalization admit an unsafe URL.
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
            return value
    except ValueError:
        pass
    return ""


def render_law_box(laws, language, year, month):
    updated = {
        "ko": f"최종 갱신: {year}년 {month}월",
        "en": f"Last updated: {MONTHS_EN[month - 1]} {year}",
        "id": f"Pembaruan terakhir: {MONTHS_ID[month - 1]} {year}",
    }[language]
    parts = [
        f"<strong>{escape(TITLES[language], quote=True)}</strong>",
        f'<span style="{UPDATED_STYLE}">{escape(updated, quote=True)}</span>',
    ]
    for group, english_heading in GROUPS.items():
        members = [row for row in laws if row["구분(ID)"] == group]
        if not members:
            continue
        heading = {"ko": members[0]["구분(KO)"], "en": english_heading, "id": group}[language]
        parts.append(f'<span style="{HEADING_STYLE}">{escape(heading, quote=True)}</span><ol>')
        for row in members:
            name = row["한글명"] if language == "ko" else row["원명(ID, 게시용)"]
            item = f'<li><b>{escape(row["약칭"], quote=True)}</b> {escape(name, quote=True)}'
            url = allowed_url(row["원문 URL"])
            if url:
                item += (
                    f' <a href="{escape(url, quote=True)}" target="_blank" rel="noopener">'
                    f'{escape(LINK_LABELS[language], quote=True)}</a>'
                )
            parts.append(item + "</li>")
        parts.append("</ol>")
    return "".join(parts)


def replace_law_boxes(bundle, laws, year, month):
    matches = list(LAW_BOX_RE.finditer(bundle))
    if len(matches) != 3:
        raise ValueError(f'lawBox:"..."가 정확히 3개여야 합니다. 발견: {len(matches)}개')
    seen = set()
    replacements = []
    for match in matches:
        old_html = json.loads(match["literal"])
        language = next(
            (lang for lang, title in TITLES.items() if old_html.startswith(f"<strong>{title}</strong>")),
            None,
        )
        if language is None or language in seen:
            raise ValueError("lawBox의 ko/en/id 제목이 각각 정확히 1개여야 합니다.")
        seen.add(language)
        html = render_law_box(laws, language, year, month)
        literal = json.dumps(html, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        replacements.append((match.start("literal"), match.end("literal"), literal))
    for start, end, literal in reversed(replacements):
        bundle = bundle[:start] + literal + bundle[end:]
    return bundle


class ModuleScriptParser(HTMLParser):
    """Find the real module tag, ignoring commented markup and inline script text."""

    def __init__(self, html):
        super().__init__(convert_charrefs=False)
        self.matches = []
        self.line_offsets = [0]
        for match in re.finditer("\n", html):
            self.line_offsets.append(match.end())
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        src = attributes.get("src") or ""
        if (tag != "script" or attributes.get("type") != "module"
                or "crossorigin" not in attributes or not BUNDLE_SRC_RE.fullmatch(src)):
            return
        if sum(name == "src" for name, _ in attrs) != 1:
            raise ValueError("모듈 script 태그에 src가 중복되어 있습니다.")
        sources = list(SRC_ATTR_RE.finditer(self.get_starttag_text()))
        if len(sources) != 1 or sources[0]["src"] != src:
            raise ValueError("모듈 script의 src는 따옴표로 감싼 assets 번들 경로여야 합니다.")
        line, column = self.getpos()
        offset = self.line_offsets[line - 1] + column
        self.matches.append((offset + sources[0].start("src"), offset + sources[0].end("src"), src))


def replace_index(index_path, original, updated):
    """Publish the new reference atomically, preserving unrelated index content."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=index_path.parent, prefix=".apply-laws-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(stat.S_IMODE(index_path.stat().st_mode))
        if index_path.read_bytes() != original:
            raise ValueError("index.html이 실행 중 변경되었습니다. 덮어쓰지 않았습니다. 다시 실행하세요.")
        os.replace(temporary, index_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def apply(xlsx, root, dry_run=False):
    laws, year, month = read_laws(xlsx)
    index_path = root / "index.html"
    original_index = index_path.read_bytes()
    index = original_index.decode("utf-8")
    scripts = ModuleScriptParser(index).matches
    if len(scripts) != 1:
        raise ValueError(f"index.html의 대상 모듈 script가 정확히 1개여야 합니다. 발견: {len(scripts)}개")
    start, end, src = scripts[0]
    source_path = root / src
    source_bytes = source_path.read_bytes()
    bundle_bytes = replace_law_boxes(source_bytes.decode("utf-8"), laws, year, month).encode("utf-8")

    # Hash the resulting content: the current filename already hashes its source.
    # Hashing the old bytes would keep that name and break immutable asset caching.
    digest = hashlib.sha256(bundle_bytes).hexdigest()[:8]
    new_src = f"./assets/index-{digest}.js"
    target_path = root / new_src
    updated_index = (index[:start] + new_src + index[end:]).encode("utf-8")
    if target_path.exists() and target_path.read_bytes() != bundle_bytes:
        raise ValueError(f"기존 번들 {target_path.name}의 내용이 다릅니다. 덮어쓰지 않았습니다.")

    if not dry_run:
        if index_path.read_bytes() != original_index or source_path.read_bytes() != source_bytes:
            raise ValueError("입력 파일이 실행 중 변경되었습니다. 다시 실행하세요.")
        if not target_path.exists():
            with target_path.open("xb") as handle:
                handle.write(bundle_bytes)
        if updated_index != original_index:
            replace_index(index_path, original_index, updated_index)

    print("[DRY RUN] 파일 쓰기 없음" if dry_run else "[OK] 법령 반영 완료")
    print(f"공개 항목: {len(laws)}개")
    for group in GROUPS:
        print(f'  {group}: {sum(row["구분(ID)"] == group for row in laws)}개')
    print(f"최종 갱신: {year}년 {month}월")
    print(f"입력 번들: {source_path.name}")
    print(f"새 파일명: assets/{target_path.name}")
    if bundle_bytes == source_bytes and updated_index == original_index:
        print("변경 없음: 동일한 내용의 번들을 재사용합니다.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xlsx", required=True, type=Path, help="'법규' 시트가 있는 엑셀 경로")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="homepage 폴더 (기본: 스크립트 기준 ../)")
    parser.add_argument("--dry-run", action="store_true", help="입력을 검증하고 요약만 출력")
    args = parser.parse_args()
    try:
        apply(args.xlsx, args.root.resolve(), args.dry_run)
    except (OSError, ValueError, BadZipFile, InvalidFileException) as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
