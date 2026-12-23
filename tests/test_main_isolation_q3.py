"""Main reading snapshots from origin/main 1ff98d0; generated documents only, no live files/DB.

The external Q3 comparison tool also uses synthetic_documents(). Baseline snapshots
are embedded below so this regression never needs git history or a scratch tree.
"""
from io import BytesIO

import pytest


def synthetic_documents(*, include_scans=False):
    import docx
    import fitz
    import openpyxl

    documents = {}

    def workbook(name, sheets):
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        for title, rows in sheets:
            ws = wb.create_sheet(title)
            for row in rows:
                ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        documents[name] = buf.getvalue()

    titles = {
        1: 'Client Intake Form', 2: 'Facility Data Form', 3: '제품 목록',
        4: '제품별 원재료 사용 매트릭스', 5: '원재료 목록', 6: '재료 구매 기록',
        7: '재료 검사 기록', 8: '생산 기록', 9: '재료 보관 기록', 10: '제품 운송 기록',
    }
    sheets = []
    for number, title in titles.items():
        heading = f'Form.{number} {title}'
        if number <= 2:
            rows = [[f'(Form.{number}) {title}'],
                    ['Client Organization / Company Name', 'SYNTHETIC CO., LTD.'],
                    ['Manufacturer Name', 'SYNTHETIC FACTORY'], ['City', 'Seoul']]
        else:
            rows = [[heading], ['No.', 'Product name' if number == 3 else 'Nama Bahan', None,
                                'Jenis Bahan', 'Produsen', 'Supplier'],
                    [None, 'KOR', 'ENG'], [1, '물' if number == 3 else '소금',
                                          'Water' if number == 3 else 'Salt', 'Raw', 'Example Ltd', 'Supplier A'],
                    [2, '-', 'Sugar', 'Raw', 'Example Ltd', 'Supplier B'],
                    [3, '※ 작성 시 모든 자료 확인', None, 'Instruction', None, None],
                    [4, 'None', '1,3-Butylene Glycol', 'Raw', None, None]]
        sheets.append((heading, rows))
        workbook(f'Form.{number}.xlsx', [(heading, rows)])
    workbook('Forms.1-10.xlsx', sheets)
    workbook('ingredients.xlsx', [('Example product', [['Example product'], ['원료명', '함량'],
             ['Water', 90], ['Ethanol', '10 %'], ['※ 작성 시 모든 자료 확인', None], ['-', None]])])

    document = docx.Document()
    document.add_paragraph('Certificate of Analysis')
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = 'Analyte'; table.cell(0, 1).text = 'Result'
    table.cell(1, 0).text = 'Lead'; table.cell(1, 1).text = '8 ppm'
    document.add_paragraph('Ethanol: 0.2 %')
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = 'Porcine DNA PCR'; table.cell(0, 1).text = 'Negative'
    table.cell(1, 0).text = 'Positive control'; table.cell(1, 1).text = 'Positive'
    document.add_paragraph('End of report')
    buf = BytesIO(); document.save(buf)
    documents['mixed_COA.docx'] = buf.getvalue()
    document = docx.Document()
    document.add_paragraph('GLHAC')
    for text in ['(Form.1) Client Intake Form 고객 접수 양식',
                 'Client Organization / Company Name\nSYNTHETIC CO., LTD.',
                 '(Form.2) Facility Data Form 시설 데이터 양식',
                 'Manufacturer Name\nSYNTHETIC FACTORY']:
        table = document.add_table(rows=1, cols=3)
        table.cell(0, 0).merge(table.cell(0, 2)).text = text
    document.add_paragraph('Statement below the table')
    buf = BytesIO(); document.save(buf)
    documents['Form.1-2.docx'] = buf.getvalue()

    texts = {
        'simulant_COA': 'Certificate of Analysis\nAnalyte | Simulant | Result\nArsenic | 3% Acetic acid | 5 ppm\nLead | 10% Ethanol | 8 ppm',
        'simulant_only_COA': 'Certificate of Analysis\nEthanol\n10 % Ethanol\nArsenic\n3 % Acetic acid',
        'result_COA': 'Certificate of Analysis\nEthanol: 2.5 % Ethanol\nLead: ND (LOD 0.5 ppm)\nArsenic: 0.3 ppm',
        'limits_COA': 'Certificate of Analysis\nEthanol: 0.2 % (limit 0.5 %)\nLead: 2 ppm (specification 5 ppm)',
        'DNA_controls_COA': 'Certificate of Analysis\nAnalyte | Sample | Positive control | Negative control\nPorcine DNA PCR | Negative | Positive | Negative',
        'DNA_positive_COA': 'Certificate of Analysis\nPorcine DNA PCR: Positive\nAnalyte | Sample | Positive control | Negative control\nPorcine DNA PCR | Negative | Positive | Negative',
        'DNA_no_controls_COA': 'Certificate of Analysis\nPorcine DNA PCR: Negative',
        'PORK-ID_COA': 'Certificate of Analysis\nPork-ID\nNegative',
        'bundle_MSDS': 'Safety Data Sheet\n1. Identification\nProduct name: Example\nRecommended use: disinfectant\n3. Composition\nEthanol 10 %\n11. Toxicological information\nBlood plasma\nProbability of MOD/SEV=0.000\fCertificate of Analysis\nEthanol: 0.2 %\nLead: 8 ppm',
        '품목제조보고서': '품목제조보고서\n제품명: 시험제품\n원재료명 및 함량\n설탕 90 %\n물 10 %\n제조방법\n혼합한다',
        'HACCP': 'Company: Synthetic Ltd\nCertificate No: QA-123\nExpiry date: 2028-12-31\n안전관리인증(HACCP) 적용인증서',
        '수입신고_시험성적서': 'Certificate of Origin\nCertificate No: 123456789012\nRemarks\nCertificate No: 987654321098 cancelled.\nProduct Quality Inspection Report\nLead: 8 ppm',
        'halal_missing_expiry': 'Halal Certificate\nCertificate No: ID12345678901234567\nBPJPH\nIssue date: 2026-01-02',
        'halal_wrong_expiry': 'Halal Certificate\nCertificate No: MUI-1234\nMUI\nExpiry date: Issue date: 2026-01-02',
        'halal_expiry': 'Halal Certificate\nCertificate No: MUI-1234\nMUI\nExpiry date: 2028-01-02',
        'registration': 'Notice\nNotice\nNotice\nNotice\n사업자등록증\n등록번호: 123-45-67890\n상호: 시험회사\n대표자: 홍길동\n사업장소재지: 서울',
        'Client Intake Form': 'Client Organization / Company Name\nSYNTHETIC CO., LTD.',
        'Facility Data Form': 'Manufacturer Name\nSYNTHETIC FACTORY',
    }
    for name, text in texts.items():
        pdf = fitz.open()
        for part in text.split('\f'):
            page = pdf.new_page()
            page.insert_text((40, 40), part, fontname='korea', fontsize=10)
        documents[name + '.pdf'] = pdf.tobytes()
        pdf.close()
    if include_scans:
        # External comparison uses installed local OCR. Unit snapshots remain
        # OCR-independent; the OCR routing itself has a deterministic test below.
        source = fitz.open()
        page = source.new_page()
        page.insert_text((45, 60), texts['품목제조보고서'], fontname='korea', fontsize=18)
        png = page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes('png')
        source.close()
        for wrapper in (False, True):
            pdf = fitz.open()
            page = pdf.new_page()
            page.insert_image(page.rect, stream=png, rotate=90)
            if wrapper:
                page.insert_text((30, 30), 'Printed email wrapper for the attached report')
            documents['품목제조보고서_' + ('메일' if wrapper else '회전') + '.pdf'] = pdf.tobytes()
            pdf.close()
    return documents


def reading_snapshot(intake, name, data):
    """The public parsing calls used by upload/reprocessing, with no DB writes."""
    lines = []
    text = intake.parse_file(name, data, ocr_sink=lines)
    classified = intake.classify(name, text)
    meta = {}
    measurements = intake.extract_measurements(text, meta)
    return {'text': str(text), 'parse_fields': getattr(text, 'parse_fields', {}),
            'ocr_lines': lines, 'classified': classified,
            'typed': intake.parse_typed_text(classified['doc_type'], name, text),
            'explicit': {dt: intake.parse_typed_text(dt, name, text)
                         for dt in ('coa_msds', 'halal_certificate', 'material_list')},
            'measurements': measurements, 'measurements_meta': meta}


def reading_only(value):
    """Risk rules were backported separately; exclude ONLY their private output.

    Text, types, confidence, field sources, extraction fields, measurements and
    all other metadata are compared without rounding, sorting lists or masking.
    """
    if isinstance(value, dict):
        return {key: reading_only(item) for key, item in value.items() if key != '_tail_screening'}
    if isinstance(value, list):
        return [reading_only(item) for item in value]
    return value


@pytest.fixture
def main_reading(monkeypatch):
    from app import intake
    monkeypatch.delenv('GLHAC_EDITION', raising=False)
    monkeypatch.setattr(intake.ai_local, 'provider', lambda: 'none')
    monkeypatch.setattr(intake.ai_local, 'llm_json', lambda *a, **kw: {'error': 'LLM_UNAVAILABLE'})
    return intake


@pytest.fixture(scope='module')
def documents():
    return synthetic_documents()


# Frozen from unmodified origin/main 1ff98d0 in an independent process (Q3 comparison).
# Section hashes keep the complete baseline response compact; failures print
# the actual section. No candidate output is used to update these expectations.
_BASELINE_SHA256 = {'Client Intake Form.pdf': {'classified': '81db21acc4b0f79a7a6fe1a50370cd0455173d8d782e365f3b7fd0b22b2fb6f8',
                            'explicit': '56920988a93bcb2226614d843096c4e527eaa4edc1d46102afdf0da669029f67',
                            'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                            'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'text': 'cd92b1f7123056e5f5190e56b87fa5a3a257a3c20939285f1311b366e41cb6cb',
                            'typed': '07f552033e36eb134359af72e315baa73f84797213167aaa26ab93a0ed503b77'},
 'DNA_controls_COA.pdf': {'classified': '924251d421932e1f773a2d3f423f045bc69f071974ce0735a90217f986b8f65c',
                          'explicit': '451cf08bf25651b7d1b35a45f10cbff33ddf0feccae53ac8917e56dc70b9d93e',
                          'measurements': 'aff0219f7f57a1bb6b7e9257f5f4d98130429eea83e9aeb5fbcc17b28133759c',
                          'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                          'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                          'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                          'text': 'b606d21683fd3fdaf5395819f50a53f11b7375759dcd36cc67f1a38ddaaf1cbd',
                          'typed': 'eb71b7fcd6a8e6504938fd02d97e359a226fda4016bcb80e1d6e4db0f2b9abd6'},
 'DNA_no_controls_COA.pdf': {'classified': 'beade2ef0c48d55b68d2cab01981f8403311597b950a9ff2782867aec1fbbce4',
                             'explicit': 'a593abda11a508477d30a1c3de7a3632589aa506191f3f65be8ab42c27ab68cd',
                             'measurements': 'aff0219f7f57a1bb6b7e9257f5f4d98130429eea83e9aeb5fbcc17b28133759c',
                             'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                             'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                             'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                             'text': '67ee4a17f977edd1f58277be509df26fba9275d94861a64cb02d305af550d91f',
                             'typed': '5a439b9dea54c6e5af62293e0483c4a6b3a06d3618ada55da7d9832ed13d21a4'},
 'DNA_positive_COA.pdf': {'classified': '00d968726d894c5ae329ba6520150ffc76bffcd7cb1aa2d703dc139757481125',
                          'explicit': '5a29c7d53564d035a15f6fc581ae880294f9add4a9e5038a2a047355a7681555',
                          'measurements': 'ed86feedb17049d044bf3bdc5a8f897bf0967f93cb636eb7adb743e6368713cc',
                          'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                          'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                          'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                          'text': 'd3779968f6b1e40a36a0e24adb403e5f66207f722507595b74393f874077723c',
                          'typed': '801d4f9d47412c375bbef83bed8d8929e602eb0579c56367739c51b19f170d3d'},
 'Facility Data Form.pdf': {'classified': 'dcb7bcf9968f28a601ffcb0cbe100ccd8bfbdff53b9b35a34e3a2d7ecedd743a',
                            'explicit': '43fe6670aaae785a9546efe15d9bcb4ec9ff9c5754e69c65e2f866bc3c0d32be',
                            'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                            'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'text': 'eb4a7452351ea6d24c79ab7de01fdbd77a667325c29d01f8f0d224115efb7b73',
                            'typed': 'fd963c47e4c71780b4dc3c60f1c9df66e1d3d0bf88514a1fa483562fe53af9d9'},
 'Form.1-2.docx': {'classified': 'dcb7bcf9968f28a601ffcb0cbe100ccd8bfbdff53b9b35a34e3a2d7ecedd743a',
                   'explicit': '3082cdea39b2d8c727f984c9b6f141193be46b16e01a8c1e37f2bfd94cf0b14f',
                   'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                   'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                   'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                   'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                   'text': '38520cc04018f8032f339424a6350f8b639b4712b8fcb1fa69004e780355d206',
                   'typed': 'ebd755e98dcd18d8cfd11adf8d98f4fe600ea23cc66b0f3fc438dfc2baecff19'},
 'Form.1.xlsx': {'classified': '818c1d2d50a62ae5bac1cdff304fbc0933052ef426fb2abe0dce9373c3d5e65b',
                 'explicit': 'e8675aacc187d273ce1ddcace62b6cfbf7f62544fa1cec9571affc579c399520',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'text': 'f2cea54d8655ebcb0dd787313e5178c1dccf1bd396571ea41b42e4eba235b0c6',
                 'typed': '336e098f6f0ea34dcd085e90d526bd4489078beef28b98d9199e71ae6244aa03'},
 'Form.10.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                  'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                  'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                  'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                  'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                  'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                  'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                  'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.2.xlsx': {'classified': 'dcb7bcf9968f28a601ffcb0cbe100ccd8bfbdff53b9b35a34e3a2d7ecedd743a',
                 'explicit': 'db34b759c04ffc9d2c46f74b5f17de5e4c6c35930b0da144b482284dbd489de4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'text': '7e182f4be3d849893e45444034a7890f2c31c990dcb4c487574acc23e1280bfd',
                 'typed': 'aa2915c0578883b8d868684155d01f49f6334db940b8dc5c5aab9bde76af9a84'},
 'Form.3.xlsx': {'classified': '40b91655a94ff41cb0512630473aef4862ba0fbc1e8c89602a77bb1a494472f9',
                 'explicit': 'f31f09c0de8393783e039d887e0643f1ff4cc84397a45d8160bb7e32868698da',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'text': '98d7fbb89613e1d532b6912568e23ed6498ce2a56e7bdf07d63625eba367e0bb',
                 'typed': '477dd6416088eb49981b3962cf9471f80204c7aa67178a0365da8bd82066dcbb'},
 'Form.4.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.5.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.6.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.7.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.8.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Form.9.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                 'explicit': '3f68026f70c17dd97cbd14efa0befeab5030a818dcfe456f84d39b65a10535b4',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                 'text': '0d77e9648f405f9e55b0037a362c127ec7fa701d931bdc7993cceca469bc4854',
                 'typed': '19071f4c77c24e3ac2dda12dde9cc1c74176a1c3c967e1a8e4df598e0f01746c'},
 'Forms.1-10.xlsx': {'classified': 'ba7dcb6e28a36bb3de9e1ea599bb3604afe38d5ec52942391cebc47add01f38d',
                     'explicit': 'ac40b911f510420ee1da9d8fbc55f25fce10caf431fd5ae00da6b8cb6c1124e6',
                     'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                     'parse_fields': '9d2b37e1ab081adb5a66a1f7b59e1c62eae90f1b8d54c50478bb9a6107908145',
                     'text': 'd8fafb9710947c5f824a21a91ab7e935cf35b16413f97ccbf98480d64aa6802c',
                     'typed': '6f913980329c6e84daeb29d81b989fe08ff248e437a0dd798145e402babe50a5'},
 'HACCP.pdf': {'classified': '13a15d7e3dead1b3d0a5276fa36ee4c6e60b864e6ba6821b3f422af3b72e0e2e',
               'explicit': '4e820b1ad5e456906c4d48515de6903f89ae80ee19de8f84b336d6d329c88527',
               'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
               'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
               'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
               'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
               'text': 'a8e2b38847679b2c852363a44034f4566ddb640a9cdac611913e00a54040e554',
               'typed': '22485d0f5bee0f9c5b98ba57b826aba3541e2d418a8cee20b441defe55c4ff0c'},
 'PORK-ID_COA.pdf': {'classified': 'ae6d50c72d842a2c232c05dde2e887bcbbce81ef7e76654d619269e7c839cbdd',
                     'explicit': 'c156a733ea200e65e98987a9195ff4fc47c69be643843a1f6fcb87e0f7647eb5',
                     'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                     'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'text': 'a30647db3ad036e82aeb80b70473d3884e8f7def0f0610e62a2aa5893227e612',
                     'typed': 'ea62173dbb201625824dba9f75a65a183e87af35ca8c4b4a1735954896e22666'},
 'bundle_MSDS.pdf': {'classified': 'd28b6d71c9b88d8720caae691176134117683c5f76fcd38ab261b8f30586bdf9',
                     'explicit': '0ce9dc4184e77df1776285153d71828a0a25617136a2f61fa356457e7682450d',
                     'measurements': '5b22606f9bfc8741e70011c6859639755e20cbe975db619e6bbd28e803f61073',
                     'measurements_meta': 'eaaa68f66a2cac8a38972eb7f25c381ab9fc989cf7e553f3340c6aab048f2260',
                     'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                     'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                     'text': '92e1da9c5762b9fef4504fc3a906f12fb5342b19f08f45ea4be671a6ac782ab6',
                     'typed': '27e6018a5abb2db60491156f7934fcadc634516dee59e62bf9a7cdcc3490008d'},
 'halal_expiry.pdf': {'classified': '062026c0079ff4ad6060aa0fc6cd998afc885c8dfaab09e31d097fa0c0eddc6c',
                      'explicit': 'da861838a832d564c8699345766a165016bf97020388ece079b9b8978ef675c9',
                      'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                      'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'text': 'e584ac39beb7bb552bae9ea04071f9811177299b9a5e0b9a094dccb18a8bdbe5',
                      'typed': 'c6fe8b14aa2486c5aadbaca237575b160139b734c3185ed809fc5af9228c68eb'},
 'halal_missing_expiry.pdf': {'classified': 'd983b5475eb570ad6eec7ac4b79bb61000b73fa9434008f32bb6e1a9862b62c1',
                              'explicit': '0b7d22bc0315b669282263a065299f4f079e7e3f4b80a0207855a056628e3e82',
                              'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                              'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                              'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                              'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                              'text': '04a55253aca8b256481cb369e405186ddc5c078be37b7c0fe0b9e625a679bffc',
                              'typed': 'f1b8d9b64dcff90152b7a5acaa76bf2870be6fdb515237fdf350cea9f577b946'},
 'halal_wrong_expiry.pdf': {'classified': '7fa9709c5e9918a181d06eefda4c96baa49e4186897795fec74cc05393cd4925',
                            'explicit': '39c89c9bbf2fd04f2459b0ac1c9350a4bfa0d38a996f97daeb0b338a5ed1983e',
                            'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                            'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                            'text': 'ae05907bfc1fa2f3851544e00485c7531ebf841027d934350fb85f265067fed4',
                            'typed': '85992cc47f18794b8e9ca20fff30fc7bf2b8cfbbbe78ada510d164e366dcee57'},
 'ingredients.xlsx': {'classified': '2ffe3471545533c3d3bf33ed7c6fd721f618caed3d100785107fee8706b8e565',
                      'explicit': '91dbb244d1932561d390a4de60a84006ba1b235170fc6f3ee4adf471278b91a1',
                      'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                      'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'text': '829331666f43c9694134f33eedbe711cbfa511a31676e6110a8e1ab5a49c1238',
                      'typed': '23dbd361a75b048100937a7dce8f109666bc155badf73a19b7c659533e8bb533'},
 'limits_COA.pdf': {'classified': '7d861c8d1c4a25cc9922f04c4e0f12fe4bfe2cda2a96b3a82afa059b365b666e',
                    'explicit': 'd4ce1acb0d29efde8f7975546dc3c0e99a1f119495a8cf754ff20dd00dd70c17',
                    'measurements': '263b9d768d74401f87132fdc53cb7b8e00ab1b7fbe5d0641200c434313a53bdb',
                    'measurements_meta': '337e086b2f0c1e6bebb6b0b43ee4b39a05ab18af2f4b1237feeb73933b5a14cf',
                    'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                    'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                    'text': '415efe58e8712015bacbb76bfe4b9efa56be1f1dcadee11553dcaa714d59f61e',
                    'typed': 'a262caf5c06da0a37664ec64e9f792a802ca8b89c8dba1f91c622c5b082f6a35'},
 'mixed_COA.docx': {'classified': 'cd7ea8862ae09dbb5639ea89a0f06470d6fb3fc1943b69d751cd6ba90b16b397',
                    'explicit': 'cc6afa8541aa71db69971b5140e7959cb05e22af078c61a944869850cf2d4a47',
                    'measurements': '95cb880070216ba8587154c6d36f8a837caeb406748b43d92103a1c6521da331',
                    'measurements_meta': 'eaced11a396ab62bec2a7e49e0b8c8d5994202b175b60e4c83fb75f3dc3a2143',
                    'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                    'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                    'text': '7e79d482d7a6bad99524a30a3aca6d356ff7ea84b7fac917daeb42f8a50d436d',
                    'typed': '00bd021bb61e3a9f94a769a58cb4d87523078a4d9a946af1c80d1b677b3808ac'},
 'registration.pdf': {'classified': 'dcb7bcf9968f28a601ffcb0cbe100ccd8bfbdff53b9b35a34e3a2d7ecedd743a',
                      'explicit': '5fa942b7ef85a13590a582a06613f56a0a0c66b7ac84087f6575aa173ff05e1a',
                      'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                      'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'text': 'db291a75ed47c33e41a6314a76df2c7aa826baf203d02a8a707696bd126eef2d',
                      'typed': 'b06a041a60ddcab20bbeae9da7c0956746604a6ce4f712401200d7ad251d2502'},
 'result_COA.pdf': {'classified': 'b0677147bab9a2c408ace938271a3decd8bfdfacf94be44cc642697b2c77a5fb',
                    'explicit': '6190ee24bd1531cd72d752d9f969824a84a06afe72b19b4329f60ab4f1a32737',
                    'measurements': '89ac12f8b20452b1dbaa8a57b9f2d3247c4cccaea55d4c3139759197143e798c',
                    'measurements_meta': '86270a72fd6be6d587fc436a6171cef7398988ea986be2514c5e39f6b840a5b7',
                    'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                    'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                    'text': '4a019911a93223acd63d85e18da9275555e0f7e5baa996b13c2388f0f20f672e',
                    'typed': '17f9d9b0bb54169dbffd1226d4ccb679a2e5e7232cdba7bb3ccfd683fd1b1890'},
 'simulant_COA.pdf': {'classified': '1c20970a64020d41bf51b54feafc7ec13dc6b141471b886cebcc1006b6f959b8',
                      'explicit': '49b047d0495d39a93085577e32b2633d94ce17a9d53f8fc8fce2181592d0d432',
                      'measurements': '477c71d20825fe296824a1441258eebf8c35caa7363a03df8230ca28350191a2',
                      'measurements_meta': 'afd218cb5dd785ef9c5367514bda9d84b8109cdd5f270ba3e2106f6705e621b8',
                      'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                      'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                      'text': 'dabcc065fd376248368fbe2e2b77da40c258a88e1ff463bf7f359ad39bb28da6',
                      'typed': 'f8e775e71dc5d05040595a917111accff7bcd93c0d28b29fa07da08cfeea0ea5'},
 'simulant_only_COA.pdf': {'classified': '63ae1ae51bdcf9dfe84a8eef62ce71641596cccd80db2d67b4c42a33bb89f3fd',
                           'explicit': 'f9a2e992238fdc53f62f648c6040b4febda8e90c0d3c73e48c855e4e6e153a12',
                           'measurements': 'e9eb70cdd067a41aed2b4f30c202d84b1c2682d53a5cf100e12c15d354911b18',
                           'measurements_meta': '995c38f7ffed7f90a32854d8454cda0b317ac071cd8bc222d9aac2e5c9ec85c0',
                           'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                           'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                           'text': '2ae366d417ada3ec73d9e484c8d791630f54b4d349014ba62b18852a50336ddb',
                           'typed': '9ea6cf74ef80164937fca74d96840fbfd27eb86894ee144b986dc519578479b4'},
 '수입신고_시험성적서.pdf': {'classified': '3339c433d31b576638d2f03843c30a2b3537eaa5c5ff268e5da24808b3094f75',
                    'explicit': 'd2a5410f65051ff909e07c1f1df44a8c4e074c7a1d004ec653c21fd99f3a8ceb',
                    'measurements': 'eece9207597acdee880285ec58006fc8bc4c95dfa2e2f5404531691f6c69cbcd',
                    'measurements_meta': 'da3826946f4b0567e52603461f697b68df1b5c5df2eb30a0a1af52f32541b1bd',
                    'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                    'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                    'text': 'd022c6d0083a4aa37da986068d5fe8395eed2632ed4621cc0e73f5b563fd8999',
                    'typed': '3dc19807c264fba056ce6f1cc6e7fc84a76620574ea3865a9ff3a286f88ad132'},
 '품목제조보고서.pdf': {'classified': 'dcb7bcf9968f28a601ffcb0cbe100ccd8bfbdff53b9b35a34e3a2d7ecedd743a',
                 'explicit': '845001e92d2bc522f9abd6e08dcb9bb98020e776ce4541879d156e58be3ea5d9',
                 'measurements': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'measurements_meta': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'ocr_lines': '4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945',
                 'parse_fields': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                 'text': '883c2c87f71fb0c690bd6466869a418ee6186f4483f91267bcabdd80342eae58',
                 'typed': 'e040721303549b8804c8016ffe42a60611357a30e08af2b8f2612f9841f60cf9'}}


@pytest.mark.parametrize('name', sorted(_BASELINE_SHA256))
def test_off_reading_matches_reference(main_reading, documents, name):
    import hashlib
    import json
    snapshot = reading_only(reading_snapshot(main_reading, name, documents[name]))
    assert snapshot.keys() == _BASELINE_SHA256[name].keys()
    for section, expected in _BASELINE_SHA256[name].items():
        actual = json.dumps(snapshot[section], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        assert hashlib.sha256(actual.encode()).hexdigest() == expected, (name, section, snapshot[section])


def test_off_docx_reads_all_paragraphs_before_tables(main_reading, documents):
    text = main_reading.parse_file('mixed_COA.docx', documents['mixed_COA.docx'])
    assert text.index('End of report') < text.index('Analyte | Result')
    text = main_reading.parse_file('Form.1-2.docx', documents['Form.1-2.docx'])
    assert text.count('SYNTHETIC CO., LTD.') == 3  # Original merged-cell layout.
    assert main_reading.classify('Form.1-2.docx', text)['doc_type'] != 'application_form'


def test_off_form_helpers_do_not_intercept_explicit_types(main_reading, documents):
    text = main_reading.parse_file('Form.3.xlsx', documents['Form.3.xlsx'])
    assert '[제품목록]' not in text and '_sheet_forms' not in text.parse_fields
    assert main_reading._form_or_photo('Form.3.xlsx', text) is None
    assert main_reading._xlsx_form_sheet('Form.6', [['No.', 'Nama Bahan'], [1, 'Sugar']]) is None
    assert main_reading.parse_typed_text('coa_msds', 'Form.3.xlsx', text)['doc_type'] == 'coa_msds'


def test_off_original_sheet_marker_is_not_a_measurement_boundary(main_reading):
    fields = {}
    main_reading._measurement_fields(fields, 'Lead: 8 ppm\n[원문 시트]\nEthanol: 0.2 %')
    assert fields['measurements'] == {'lead_ppm': 8.0, 'ethanol_pct': .2}


def test_off_does_not_invoke_new_measurement_or_document_parsers(main_reading, documents, monkeypatch):
    from app import measurement_evidence, measurement_tables, manufacturing_report, preassess_sds, preassess_context
    def unexpected(*args, **kwargs):
        pytest.fail('Edition parser reached by the main reading path')
    for module, names in ((measurement_evidence, ('collect',)),
                          (measurement_tables, ('pdf_page', 'docx', 'xlsx')),
                          (manufacturing_report, ('parse', 'title_evidence')),
                          (preassess_sds, ('sections',)), (preassess_context, ('pdf_evidence',)),
                          (main_reading, ('_mask_test_media', '_mask_pork_controls'))):
        for name in names:
            monkeypatch.setattr(module, name, unexpected)
    for name in ('simulant_COA.pdf', 'DNA_controls_COA.pdf', '품목제조보고서.pdf',
                 'HACCP.pdf', 'bundle_MSDS.pdf', 'mixed_COA.docx', 'Forms.1-10.xlsx'):
        reading_snapshot(main_reading, name, documents[name])


def test_off_report_ocr_does_not_rotate_or_replace_native_wrapper(main_reading, monkeypatch):
    import fitz
    calls = []
    def ocr(data, ext, sink=None):
        calls.append(sink)
        return main_reading._ParsedText('unrecognized sideways text', {})
    monkeypatch.setattr(main_reading, '_ocr_bytes', ocr)
    source = fitz.open()
    source.new_page().insert_text((40, 40), 'sideways scan')
    image = source[0].get_pixmap().tobytes('png')
    source.close()
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_image(page.rect, stream=image, rotate=90)
    data = pdf.tobytes()
    text = main_reading.parse_file('품목제조보고서.pdf', data)
    assert str(text) == 'unrecognized sideways text\n'
    assert text.parse_fields == {} and calls == [None]
    calls.clear()
    page.insert_text((40, 40), 'Printed email wrapper with more than twenty characters')
    text = main_reading.parse_file('품목제조보고서.pdf', pdf.tobytes())
    assert 'Printed email wrapper' in text and calls == []
    assert '_ocr_rotations' not in text.parse_fields
    pdf.close()


def test_off_unknown_application_type_uses_original_fallback(main_reading):
    text = '(Form.1) Client Intake Form\nClient Name\nExample Person'
    actual = main_reading.parse_typed_text('application_form', 'scan.txt', text)
    expected = main_reading.parse_typed_text('unknown_type', 'scan.txt', text)
    assert actual == expected


@pytest.mark.parametrize('provider', ['none', 'openai'])
def test_off_classifier_does_not_offer_or_accept_application_form(main_reading, monkeypatch, provider):
    prompts = []
    def response(system, *args, **kwargs):
        prompts.append(system)
        return {'doc_type': 'application_form', 'confidence': .9, 'fields': {}}
    monkeypatch.setattr(main_reading.ai_local, 'llm_json', response)
    monkeypatch.setattr(main_reading.ai_local, 'provider', lambda: provider)
    result = main_reading.classify('scan.txt', 'Unlabelled document\nExample Company')
    assert result['doc_type'] == 'other'
    assert prompts and all('application_form' not in system for system in prompts)


def test_off_extra_xlsx_cells_feed_risk_scan_without_changing_reading(main_reading):
    import openpyxl
    def workbook(note):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Example product'])
        ws.append(['원료명', '비고'])
        ws.append(['Water', note])
        buffer = BytesIO()
        wb.save(buffer)
        return buffer.getvalue()
    normal = reading_snapshot(main_reading, 'ingredients.xlsx', workbook(None))
    flagged = reading_snapshot(main_reading, 'ingredients.xlsx', workbook('Pork'))
    assert reading_only(flagged) == reading_only(normal)
    assert 'Pork' not in flagged['text']
    assert flagged['parse_fields']['_tail_screening']['keyword_risk'] == 'high'


def test_off_reparse_does_not_import_edition_metadata(main_reading):
    text = 'Certificate of Analysis\nEthanol: 0.2 %'
    expected = main_reading.parse_typed_text('coa_msds', 'COA.txt', text)
    actual = main_reading.parse_typed_text('coa_msds', 'COA.txt', text, fields={
        '_tables': [{'unread': True}], '_tables_error': 'saved'})
    assert actual == expected


def _extra_sheet_workbook(rows):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.append(['원료명', 'INS No.'])
    wb.active.append(['정제수', '-'])
    ws = wb.create_sheet('Sheet2')
    for row in rows:
        ws.append(row)
    buffer = BytesIO()
    wb.save(buffer)
    wb.close()
    return buffer.getvalue()


@pytest.mark.parametrize('rows,risky,excluded', [
    ([['Ingredients', 'Note'], ['Porcine DNA', 'PCR', 'Positive']], True, False),
    ([['Ingredients', 'Note'], ['돼지 유전자', 'PCR', '검출']], True, False),
    ([['Ingredients', 'Content'], ['Ethanol', 'Content', '5%']], True, False),
    ([['Parameter', 'Result'], ['Porcine DNA', 'Negative']], False, True),
    ([['Porcine DNA', 'PCR', 'Positive']], True, False),
    ([['Porcine DNA', 'PCR', 'Negative']], True, False),
])
def test_off_extra_sheet_preserves_scan_context(main_reading, monkeypatch, rows, risky, excluded):
    data = _extra_sheet_workbook(rows)
    text = main_reading.parse_file('sample.xlsx', data)
    assert '[원문 시트]' not in text
    assert rows[-1][0] not in text
    result = main_reading.classify('sample.xlsx', text)
    fields = result['fields']
    scan = fields.get('_tail_screening', {})
    assert bool(scan.get('risk_hits') or scan.get('haram_hits')) == risky
    assert bool(fields.get('_measurement_excluded')) == excluded
    if excluded:
        evidence = text.parse_fields['_measurement_excluded']
        assert len(evidence) == 1
        assert evidence == fields['_measurement_excluded']
        assert evidence[0]['row'] == ' | '.join(rows[-1])
        assert evidence[0]['location']['start'] > len(text)
        assert evidence[0]['location']['line'] > len(text.splitlines())
        assert evidence[0]['reason'] == ('test_table_result' if len(rows) > 1 else 'explicit_test_result')
        assert not scan.get('haram_hits')
    monkeypatch.setenv('GLHAC_EDITION', 'preassess')
    on_text = main_reading.parse_file('sample.xlsx', data)
    on_fields = main_reading.classify('sample.xlsx', on_text)['fields']
    on_scan = on_fields.get('_tail_screening', {})
    for key in ('verdict', 'keyword_risk', 'haram_hits', 'risk_hits'):
        assert scan.get(key) == on_scan.get(key)
    assert bool(on_fields.get('_measurement_excluded')) == excluded


@pytest.mark.parametrize('risk', ['Lard', 'Pork'])
def test_off_reparse_preserves_extra_sheet_risk(main_reading, risk):
    text = main_reading.parse_file('sample.xlsx', _extra_sheet_workbook([[risk]]))
    classified = main_reading.classify('sample.xlsx', text)
    saved = classified['fields']
    assert saved['_tail_screening']['haram_hits']
    assert risk not in text
    plain = str(text)
    expected = main_reading.parse_typed_text('material_list', 'sample.xlsx', plain)
    reparsed = main_reading.parse_typed_text('material_list', 'sample.xlsx', plain, fields=saved)
    assert reparsed['fields']['_tail_screening'] == saved['_tail_screening']
    assert reading_only(reparsed) == reading_only(expected)


@pytest.mark.parametrize('edition', ['', 'preassess'])
@pytest.mark.parametrize('error', ['CORRUPT', 'PIXEL_LIMIT'])
def test_reparse_ocr_error_is_common_safety_guard(main_reading, monkeypatch, edition, error):
    monkeypatch.setenv('GLHAC_EDITION', edition)
    text = 'Certificate No: ID12345678901234567\nIssuer: MUI\nExpiry Date: 2028-01-01'
    normal = main_reading.parse_typed_text('halal_certificate', 'cert.pdf', text)
    assert normal['confidence'] > 0.0
    result = main_reading.parse_typed_text('halal_certificate', 'cert.pdf', text,
                                         fields={'_ocr_error': error})
    assert result['fields']['_ocr_error'] == error
    assert result['confidence'] == 0.0
    assert str(result['text']) == text


@pytest.mark.parametrize('mode', ['error', 'exception', 'no_budget', 'reserved_budget', 'unsupported_type'])
def test_off_ai_fallback_matches_main_unknown_requested_type(main_reading, monkeypatch, mode):
    calls = []
    def response(*args, **kwargs):
        calls.append(args)
        if mode == 'exception':
            raise TimeoutError('synthetic timeout')
        if mode == 'unsupported_type':
            return {'doc_type': 'application_form', 'confidence': .9, 'fields': {}}
        return {'error': 'LLM_UNAVAILABLE'}
    budget = main_reading.DocumentBudget()
    if mode in ('no_budget', 'reserved_budget'):
        budget.used = budget.limit - (mode == 'reserved_budget')
    monkeypatch.setattr(main_reading.ai_local, 'provider', lambda: 'openai')
    monkeypatch.setattr(main_reading.ai_local, 'llm_json', response)
    monkeypatch.setattr(main_reading, 'current_budget', lambda **kwargs: budget)
    result = main_reading.parse_typed_text('application_form', 'unknown.pdf', 'plain body text')
    # mg/main in a separate process preserves an explicitly requested unknown
    # type in all five AI/fallback paths (fallback-main.json).
    assert result['doc_type'] == 'application_form'
    assert bool(calls) == (mode not in ('no_budget', 'reserved_budget'))
