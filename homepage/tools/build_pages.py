#!/usr/bin/env python3
"""Regenerate the public certification JSON from Excel (requires openpyxl).

python3 homepage/tools/build_pages.py --xlsx /path/to/data.xlsx [--dry-run]
Row 1 contains editorial rules; row 2 contains headers. Only the explicit
public columns below are exported. The workbook is never modified.
"""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


OUTPUT_DIR = Path(__file__).resolve().parents[1] / "data"
STATUS_LABELS = {
    "ok": {"id": "Tersedia", "ko": "인증 가능", "en": "Available"},
    "wip": {
        "id": "Dalam proses perluasan",
        "ko": "인정 확대 추진 중",
        "en": "Accreditation in progress",
    },
}
PUBLIC_HEADERS = {
    "인증범위": (
        "정렬", "구분", "범위명(ID)", "범위명(KO)",
        "설명(ID, 게시용)", "설명(KO)", "적용 기준", "상태 코드",
    ),
    "인증절차_단계": (
        "번호", "단계명(ID, 게시용)", "단계명(KO)",
        "진행 주체(ID)", "진행 주체(KO)", "내용(ID, 게시용)", "내용(KO)",
    ),
    "준비서류": (
        "구분", "탭(ID)", "서류명(ID, 게시용)", "서류명(KO)",
        "대상(ID)", "대상(KO)", "비고(ID, 게시용)", "비고(KO)",
    ),
}
OPTIONAL_HEADERS = {
    "인증범위": ("범위명(EN)",),
    "인증절차_단계": ("예외 경로(ID, 흐름도)", "예외 경로(KO)"),
    "준비서류": (),
}


def text(value):
    return "" if value is None else str(value).strip()


def public_items(value):
    """Drop the whole item/line even when a private marker is in its middle."""
    return [
        line.strip()
        for item in text(value).split(" | ")
        for line in item.splitlines()
        if line.strip() and "[Konfirmasi]" not in line and "[확인" not in line
    ]


def public_text(value):
    return "\n".join(
        line for line in text(value).splitlines()
        if "[Konfirmasi]" not in line and "[확인" not in line
    )


def translations(row, id_column, ko_column, en_column=None):
    result = {"id": public_text(row[id_column]), "ko": public_text(row[ko_column])}
    if en_column and row.get(en_column):
        result["en"] = public_text(row[en_column])
    return result


def read_rows(workbook, sheet_name):
    if sheet_name not in workbook.sheetnames:
        raise ValueError(f"시트가 없습니다: {sheet_name}")
    rows = workbook[sheet_name].iter_rows(values_only=True)
    notice = " ".join(text(value) for value in next(rows, ())).strip()
    if not notice:
        raise ValueError(f"{sheet_name}: 1행 안내문이 비어 있습니다.")
    headers = [text(value) for value in next(rows, ())]
    required = PUBLIC_HEADERS[sheet_name]
    for name in required:
        if headers.count(name) != 1:
            raise ValueError(f"{sheet_name}: 2행 헤더 {name!r}가 정확히 1개 있어야 합니다.")
    allowed = list(required)
    for name in OPTIONAL_HEADERS[sheet_name]:
        if headers.count(name) > 1:
            raise ValueError(f"{sheet_name}: 2행 헤더 {name!r}가 중복되었습니다.")
        if name in headers:
            allowed.append(name)
    columns = {name: headers.index(name) for name in allowed}
    result = []
    for number, values in enumerate(rows, 3):
        row = {name: text(values[index]) for name, index in columns.items()}
        if any(row.values()):
            result.append((number, row))
    return result


def positive_integer(value, location):
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise ValueError(f"{location}: 양의 정수가 필요합니다: {value!r}")
    return int(value)


def check_order(items, key, sheet):
    values = [item[key] for item in items]
    if not values or len(values) != len(set(values)):
        raise ValueError(f"{sheet}: 데이터가 비어 있거나 순서가 중복되었습니다.")
    items.sort(key=lambda item: int(item[key]))


def build_data(xlsx):
    workbook = load_workbook(xlsx, read_only=True, data_only=True)
    try:
        scopes = []
        for number, row in read_rows(workbook, "인증범위"):
            status = row["상태 코드"]
            if status not in STATUS_LABELS:
                raise ValueError(f"인증범위 {number}행: 알 수 없는 상태 코드 {status!r} (ok/wip만 허용)")
            group = public_text(row["구분"])
            match = re.fullmatch(r"([^()]+)\(([^()]+)\)", group)
            group_labels = {"id": match[1], "ko": match[2]} if match else {"id": group, "ko": group}
            scopes.append({
                "order": positive_integer(row["정렬"], f"인증범위 {number}행 정렬"),
                "group": group_labels,
                "name": translations(row, "범위명(ID)", "범위명(KO)", "범위명(EN)"),
                "description": translations(row, "설명(ID, 게시용)", "설명(KO)"),
                "standard": public_text(row["적용 기준"]),
                "status": status,
                "badge": STATUS_LABELS[status],
            })
        check_order(scopes, "order", "인증범위")

        steps = []
        for number, row in read_rows(workbook, "인증절차_단계"):
            order = positive_integer(row["번호"], f"인증절차_단계 {number}행 번호")
            exception = {"id": public_text(row.get("예외 경로(ID, 흐름도)"))}
            if row.get("예외 경로(KO)"):
                exception["ko"] = public_text(row["예외 경로(KO)"])
            steps.append({
                "number": f"{order:02d}",
                "name": translations(row, "단계명(ID, 게시용)", "단계명(KO)"),
                "actor": translations(row, "진행 주체(ID)", "진행 주체(KO)"),
                "content": {"id": public_items(row["내용(ID, 게시용)"]), "ko": public_items(row["내용(KO)"])},
                "exception": exception,
            })
        check_order(steps, "number", "인증절차_단계")

        documents = []
        for number, row in read_rows(workbook, "준비서류"):
            if not row["탭(ID)"] or row["대상(ID)"] not in ("Semua", "Produsen"):
                raise ValueError(f"준비서류 {number}행: 탭(ID) 또는 대상(ID)을 확인하세요.")
            documents.append({
                "group": public_text(row["구분"]),
                "tab": public_text(row["탭(ID)"]),
                "name": translations(row, "서류명(ID, 게시용)", "서류명(KO)"),
                "audience": translations(row, "대상(ID)", "대상(KO)"),
                "note": translations(row, "비고(ID, 게시용)", "비고(KO)"),
            })
        for sheet, items in (("인증범위", scopes), ("인증절차_단계", steps), ("준비서류", documents)):
            if not items or any(not item["name"]["id"] or not item["name"]["ko"] for item in items):
                raise ValueError(f"{sheet}: 공개 이름(ID/KO)이 비어 있습니다.")
        return {"items": scopes}, {"steps": steps, "documents": documents}
    finally:
        workbook.close()


def build(xlsx, output_dir=OUTPUT_DIR, dry_run=False):
    scopes, procedure = build_data(xlsx)
    payloads = {
        "cakupan.json": json.dumps(scopes, ensure_ascii=False, indent=2) + "\n",
        "prosedur.json": json.dumps(procedure, ensure_ascii=False, indent=2) + "\n",
    }
    # Validate both sheets' outputs before touching any published file.
    if not dry_run:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        staged = []
        try:
            for name, content in payloads.items():
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output_dir, delete=False) as handle:
                    staged.append((Path(handle.name), output_dir / name))
                    handle.write(content)
                Path(handle.name).chmod(0o644)
            for temporary, destination in staged:
                os.replace(temporary, destination)
        finally:
            for temporary, _ in staged:
                temporary.unlink(missing_ok=True)
    counts = Counter(item["status"] for item in scopes["items"])
    tabs = Counter(item["tab"] for item in procedure["documents"])
    prefix = "[DRY RUN] " if dry_run else ""
    print(f"{prefix}인증범위 {len(scopes['items'])}개 (ok {counts['ok']} / wip {counts['wip']})")
    print(f"{prefix}인증절차 {len(procedure['steps'])}단계 / 준비서류 {len(procedure['documents'])}종 ({len(tabs)}개 탭)")
    for tab, count in tabs.items():
        print(f"  {tab}: {count}종")
    print("파일 변경 없음" if dry_run else f"생성: {output_dir}/cakupan.json, prosedur.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xlsx", required=True, type=Path, help="원본 엑셀 파일")
    parser.add_argument("--dry-run", action="store_true", help="검증과 요약만 수행, 파일 저장 안 함")
    args = parser.parse_args()
    try:
        build(args.xlsx, dry_run=args.dry_run)
    except (OSError, ValueError, BadZipFile, InvalidFileException) as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
