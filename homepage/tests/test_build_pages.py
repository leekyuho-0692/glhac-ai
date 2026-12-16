"""Public/private Excel boundary, validation and reproducible output contracts."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook, load_workbook


spec = importlib.util.spec_from_file_location("build_pages", Path(__file__).resolve().parents[1] / "tools/build_pages.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class BuildPagesTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.xlsx = self.root / "source.xlsx"
        self.output = self.root / "public"
        workbook = Workbook()
        workbook.remove(workbook.active)
        records = {
            "인증범위": [
                (2, "Jasa(서비스)", "Jasa", "서비스", "Deskripsi | asli", "설명", "기준", "wip", "Service"),
                (1, "Produk(제품)", "Pangan", "식품", "<b>Asli</b>", "식품 설명", "기준", "ok", "Food"),
            ],
            "인증절차_단계": [
                ("01", "Permohonan", "신청", "Pemohon", "신청업체",
                 "Pertama. | Tempat: [Konfirmasi] | Terakhir.\n[Konfirmasi] rahasia",
                 "첫 항목 | 접수처: [확인 필요] | 마지막 항목\n[확인 필요]", "Pengecualian", "예외"),
            ],
            "준비서류": [("A", "Dokumen Awal", "Dokumen", "서류", "Semua", "공통", "Catatan", "비고")],
        }
        for name, rows in records.items():
            sheet = workbook.create_sheet(name)
            sheet.append(["안내문: 공개 열만 사용, 확인 항목 비공개"])
            sheet.append([*builder.PUBLIC_HEADERS[name], *builder.OPTIONAL_HEADERS[name], "현재 사이트", "내부 메모"])
            for row in rows:
                sheet.append([*row, "PRIVATE_SITE", "PRIVATE_MEMO"])
        workbook.save(self.xlsx)
        workbook.close()

    def run_build(self, dry_run=False):
        with contextlib.redirect_stdout(io.StringIO()):
            builder.build(self.xlsx, self.output, dry_run=dry_run)

    def test_public_content_order_and_language_fallback(self):
        scopes, procedure = builder.build_data(self.xlsx)
        self.assertEqual([item["order"] for item in scopes["items"]], [1, 2])
        self.assertEqual(scopes["items"][0]["name"]["en"], "Food")
        self.assertEqual(scopes["items"][0]["description"]["id"], "<b>Asli</b>")
        self.assertEqual(scopes["items"][1]["description"]["id"], "Deskripsi | asli")
        self.assertNotIn("en", scopes["items"][0]["description"])
        self.assertNotIn("en", procedure["steps"][0]["name"])
        self.assertEqual(scopes["items"][1]["badge"]["en"], "Accreditation in progress")
        serialized = json.dumps([scopes, procedure], ensure_ascii=False)
        self.assertNotIn("PRIVATE_", serialized)
        self.assertNotIn("현재 사이트", serialized)

    def test_private_markers_remove_whole_items_and_lines(self):
        _, procedure = builder.build_data(self.xlsx)
        step = procedure["steps"][0]
        self.assertEqual(step["content"]["id"], ["Pertama.", "Terakhir."])
        self.assertEqual(step["content"]["ko"], ["첫 항목", "마지막 항목"])
        self.assertEqual(step["exception"], {"id": "Pengecualian", "ko": "예외"})

    def test_invalid_status_preserves_both_existing_files(self):
        self.run_build()
        before = {path.name: path.read_bytes() for path in self.output.iterdir()}
        workbook = load_workbook(self.xlsx)
        workbook["인증범위"].cell(3, builder.PUBLIC_HEADERS["인증범위"].index("상태 코드") + 1, "unknown")
        workbook.save(self.xlsx)
        workbook.close()
        with self.assertRaisesRegex(ValueError, "상태 코드"):
            self.run_build()
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.output.iterdir()})

    def test_dry_run_makes_no_directory_or_changes(self):
        self.run_build(dry_run=True)
        self.assertFalse(self.output.exists())
        self.run_build()
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.output.iterdir()}
        self.run_build(dry_run=True)
        self.assertEqual(before, {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.output.iterdir()})

    def test_regeneration_is_deterministic_and_source_unchanged(self):
        source = self.xlsx.read_bytes()
        self.run_build()
        before = {path.name: path.read_bytes() for path in self.output.iterdir()}
        self.run_build()
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.output.iterdir()})
        self.assertEqual(source, self.xlsx.read_bytes())

    def test_optional_english_and_exception_columns_can_be_absent(self):
        workbook = load_workbook(self.xlsx)
        for name in ("인증범위", "인증절차_단계"):
            start = len(builder.PUBLIC_HEADERS[name]) + 1
            workbook[name].delete_cols(start, len(builder.OPTIONAL_HEADERS[name]))
        workbook.save(self.xlsx)
        workbook.close()
        scopes, procedure = builder.build_data(self.xlsx)
        self.assertNotIn("en", scopes["items"][0]["name"])
        self.assertEqual(procedure["steps"][0]["exception"], {"id": ""})


if __name__ == "__main__":
    unittest.main()
