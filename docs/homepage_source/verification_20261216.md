# 2026-12-16 홈페이지 반영·검증 기록

레포 작업만 수행했다. 커밋과 서버 업로드는 하지 않았다.

## 반영 내용

- 공개 페이지: `homepage/{keunggulan,berita,cakupan,prosedur}/index.html`.
- 공통 파일: `homepage/assets/glhac-sub.css`, `glhac-sub.js`; 공개 절차 이미지 18개.
- 홈: `homepage/index.html`의 기존 DOM 보정 블록에 드롭다운, 공개 목록, 언어 연동,
  상세 절차·범위 버튼을 반영했다. 원래 문의 노드, 인증 인계·ref 처리, 가로 슬라이드 코드를 유지했다.
- 새 번들: `homepage/assets/index-ed7ce730.js`. 필수 문구 18개 × 3개 언어(54값),
  추가 메뉴 키와 상세 버튼을 반영했다. `lawBtn`, `heroDesc`, `heroConsultBtn`, `lawBox`의
  12개 언어별 값은 이전 번들과 동일하다. 기존 번들 2개는 유지했다.
- 재실행 도구: `homepage/tools/apply_home_i18n.py`. 같은 입력 재실행은 파일·수정시각까지 변경 없음.
- 미승인 페이지 8개와 전용 이미지·공통 자산 원본: `docs/homepage_pending/`.
- 엑셀 기반 원본 11개: `docs/homepage_disabled/excel_pages/`. 기존 페이지 HTML·테스트도 함께 보관했다.
- `berita`의 비공개 활동 사진 참조 8개를 텍스트 썸네일로 바꿨다.
  인증범위의 서비스 상담 링크 4개는 루트 `/board/`로 연결했다.

## 숨긴 링크

| 경로 | 메뉴·버튼 |
| --- | --- |
| `/struktur/` | 조직도 |
| `/auditor/` | 할랄 심사원 |
| `/kegiatan/` | 주요 활동·대외협력 |
| `/kegiatan/#kegiatan` | 소식 > 행사·활동 |
| `/halal-haram/` | 할랄·하람의 이해 |
| `/regulasi/` | 관련 법규 |
| `/biaya/` | 인증비용 메뉴, 인증절차·인증범위 본문 비용 링크 |
| `/ketentuan-logo/` | 인증마크·로고 사용 규정 |
| `/layanan-kontak/` | 물류·포장·프로세스 문의 메뉴 |

공개 하위 페이지 HTML 4개에서 38개 링크가 `hidden` + `data-page-href` 상태로 보관된다.
공개 목록에 없는 링크에는 실제 `href`를 부여하지 않는다. 홈 메뉴에서도 같은 목록으로 숨긴다.
`?preview=1`은 페이지 공개 목록을 우회하지 않는다. `KEGIATAN_ENABLED = false` 유지.

## 수행한 검사

| 검사 | 결과 |
| --- | --- |
| 공개 경계·번역·번들 안전 갱신 회귀 검사 | 13/13 통과 |
| 이동한 엑셀 생성기 기존 회귀 검사 | 6/6 통과 |
| 배포 JavaScript·인라인 스크립트 문법 | 9/9 통과 |
| 새 Python 파일 문법 | 3/3 통과 |
| HTML·번들 HTML 템플릿의 로컬 참조 | 89건, 서로 다른 대상 22개, 누락 0 |
| 정적 HTML의 활성 미승인 경로 href | 0 |
| 새 외부 스크립트 | 0 (Google Fonts 허용) |
| 두 공개 목록과 URL 허용 함수 | 일치, 미승인 경로·query·hash·index.html·절대주소 차단 |
| 보관된 엑셀 관련 파일 원본 일치 | 11/11 바이트 일치 |
| 미승인 페이지 원본 일치 | 8/8 바이트 일치 |
| 공개 절차 이미지 원본 일치 | 18/18 바이트 일치 |
| 기존 인증 인계/ref 및 가로 슬라이드 블록 | 2/2 변경 없음 |
| git diff --check | 통과 |

## 수행하지 못한 브라우저 검사

Playwright Chromium 실행이 macOS `MachPortRendezvousServer bootstrap_check_in:
Permission denied (1100)` 오류로 종료됐다. `python3 -m http.server`도 소켓 bind 단계에서
`PermissionError: [Errno 1] Operation not permitted`로 종료됐다.

따라서 **브라우저 0/30 조합, 스크린샷 0개**다. 실제 콘솔 오류·HTTP 404 개수,
1366/390 화면 배치, 드롭다운 조작, 홈→하위 페이지 언어 유지 결과는 미측정이다.
정적 검사의 0건을 실제 브라우저 측정 결과로 해석하지 않는다.

실행 가능한 환경에서 다음 명령으로 30조합 및 언어 이동 24회, ref/모의 인증 인계를 검증한다.
검사 도구는 문법·CLI만 검증됐고 실제 브라우저 실행은 아직 하지 못했다.

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory homepage
# 다른 터미널
python3 homepage/tools/check_home_browser.py --url http://127.0.0.1:8765 --screenshots /private/tmp/claude-501/-Users-dany-IdeaProjects-llmdev/b432c42e-490c-4cb7-9136-a44dcba242b9/scratchpad
```

성공한 화면은 위 폴더의 `home1216_*.png`로 저장된다. 이번 정적 검증 결과 JSON은
같은 폴더의 `home1216_validation.json`에 저장했다.

## 파이프라인

요청대로 cli-v2를 먼저 호출했다. Port 1이 `api.openai.com` DNS/연결 실패로 REJECT되어
AGENTS.md의 “cli-v2가 실패했을 때 fallback” 허용에 따라 직접 반영했다.

## 전체 작업 파일 목록

`이동 전`은 원래 homepage 경로이며 보관본은 위 archive에 유지되어 있다.

| 상태 | 파일 |
| --- | --- |
| 수정 | `homepage/README.md` |
| 이동 전 | `homepage/assets/certification-pages.css` |
| 이동 전 | `homepage/assets/certification-pages.js` |
| 수정 | `homepage/cakupan/index.html` |
| 이동 전 | `homepage/data/cakupan.json` |
| 이동 전 | `homepage/data/prosedur.json` |
| 수정 | `homepage/index.html` |
| 이동 전 | `homepage/prosedur/img/GLHAC_dokumen_per_tahap_ID.png` |
| 이동 전 | `homepage/prosedur/img/GLHAC_prosedur_sertifikasi_PC_ID.png` |
| 이동 전 | `homepage/prosedur/img/GLHAC_prosedur_sertifikasi_mobile_ID.png` |
| 수정 | `homepage/prosedur/index.html` |
| 이동 전 | `homepage/tests/test_build_pages.py` |
| 이동 전 | `homepage/tools/build_pages.py` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/README.md` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/assets/certification-pages.css` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/assets/certification-pages.js` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/cakupan/index.html` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/prosedur/img/GLHAC_dokumen_per_tahap_ID.png` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/prosedur/img/GLHAC_prosedur_sertifikasi_PC_ID.png` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/prosedur/img/GLHAC_prosedur_sertifikasi_mobile_ID.png` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/prosedur/index.html` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/tests/test_build_pages.py` |
| 추가/보관 | `docs/homepage_disabled/excel_pages/tools/build_pages.py` |
| 추가/보관 | `docs/homepage_pending/README.md` |
| 추가/보관 | `docs/homepage_pending/assets/glhac-sub.css` |
| 추가/보관 | `docs/homepage_pending/assets/glhac-sub.js` |
| 추가/보관 | `docs/homepage_pending/auditor/index.html` |
| 추가/보관 | `docs/homepage_pending/biaya/index.html` |
| 추가/보관 | `docs/homepage_pending/halal-haram/index.html` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt01_bpjph_certificate_ceremony_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt01_bpjph_certificate_ceremony_2.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt02_yongma_plaque_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt02_yongma_plaque_2.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt03_coex_visit_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt03_coex_visit_2.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt04_silla_univ_lecture_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt04_silla_univ_lecture_2.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt05_mou_kml_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/kegiatan/evt06_h20_jakarta_1.jpg` |
| 추가/보관 | `docs/homepage_pending/img/logo/bpjph_lhln_accreditation_certificate.png` |
| 추가/보관 | `docs/homepage_pending/img/logo/example_label_halal_indonesia_with_glhac.png` |
| 추가/보관 | `docs/homepage_pending/img/logo/glhac_certification_mark.png` |
| 추가/보관 | `docs/homepage_pending/img/logo/glhac_logo_horizontal.png` |
| 추가/보관 | `docs/homepage_pending/img/perusahaan/company_drjcos.png` |
| 추가/보관 | `docs/homepage_pending/img/perusahaan/company_ecobio.png` |
| 추가/보관 | `docs/homepage_pending/img/perusahaan/company_hamyang_sanyangsam.png` |
| 추가/보관 | `docs/homepage_pending/img/perusahaan/company_jilgyungyi.png` |
| 추가/보관 | `docs/homepage_pending/img/perusahaan/company_yongma_logistics.png` |
| 추가/보관 | `docs/homepage_pending/kegiatan/index.html` |
| 추가/보관 | `docs/homepage_pending/ketentuan-logo/index.html` |
| 추가/보관 | `docs/homepage_pending/layanan-kontak/index.html` |
| 추가/보관 | `docs/homepage_pending/regulasi/index.html` |
| 추가/보관 | `docs/homepage_pending/struktur/index.html` |
| 추가/보관 | `docs/homepage_source/README.md` |
| 추가/보관 | `docs/homepage_source/home-patch/01_home_nav.html` |
| 추가/보관 | `docs/homepage_source/home-patch/02_home_nav.css` |
| 추가/보관 | `docs/homepage_source/home-patch/03_home_i18n.json` |
| 추가/보관 | `docs/homepage_source/verification_20261216.md` |
| 추가/보관 | `homepage/assets/glhac-sub.css` |
| 추가/보관 | `homepage/assets/glhac-sub.js` |
| 추가/보관 | `homepage/assets/index-ed7ce730.js` |
| 추가/보관 | `homepage/berita/index.html` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_en.png` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_en.svg` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_id.png` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_id.svg` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_ko.png` |
| 추가/보관 | `homepage/img/prosedur/docs_stage_ko.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_en.png` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_en.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_id.png` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_id.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_ko.png` |
| 추가/보관 | `homepage/img/prosedur/flow_mobile_ko.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_en.png` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_en.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_id.png` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_id.svg` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_ko.png` |
| 추가/보관 | `homepage/img/prosedur/flow_pc_ko.svg` |
| 추가/보관 | `homepage/keunggulan/index.html` |
| 추가/보관 | `homepage/tests/test_home_publish.py` |
| 추가/보관 | `homepage/tools/apply_home_i18n.py` |
| 추가/보관 | `homepage/tools/check_home_browser.py` |
