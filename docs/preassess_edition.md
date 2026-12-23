# GL-HAC 사전심사 전용판 구현 보고

작업 기준: `feat/preassess-edition`, `origin/main c48f161`. 커밋·push·배포는 하지 않았다.

`GLHAC_EDITION=preassess`일 때 `/pre/` 화면과 `/pe` API를 사용한다. 환경변수가 없거나 다른 값이면 기존 요청을 ASGI에서 그대로 전달하고 `/pe`, `/pre`는 404로 처리한다. 신규 라우트는 기존 OpenAPI에도 추가하지 않는다. 기준 커밋과 변경본의 정렬된 OpenAPI JSON을 `cmp`로 대조했고 바이트가 일치했다(SHA-256 `cecac8534abe67f9129060191e5425a5d7ad858550dbcb39d3a47bdfd75be1f2`).

```sh
GLHAC_EDITION=preassess
GLHAC_UPLOAD_MAX_MB=200  # 정수 MB(1~200), 미설정은 20MB, 잘못된 값/범위 밖은 경고 후 20MB; 변경 후 재시작
GLHAC_PE_REVIEWER=admin
# 기존 admin 또는 auditor 계정의 username을 지정한다.
GLHAC_PE_ORG_NAME="Halal Pre-Assessment"
GLHAC_PE_DEFAULT_LANG=ko
GLHAC_PE_TZ=Asia/Seoul
# 전용판은 2인확인 없음. GLHAC_TWO_PERSON=strict도 전용판 finalize에는 적용되지 않는다.
# 선택: GLHAC_PE_LOGO_URL=https://기관주소/logo.png
```

업로드 MB는 기존처럼 `1024 * 1024`바이트 기준이다. `GLHAC_UPLOAD_MAX_MB`는 인증 업로드·원본 보관에 적용하며, 공개 `/auth/ocr-extract`·`/auth/register`의 원본 한도는 설정과 무관하게 **20MB**다. 공개 본문은 20MB의 base64 길이 + 64KiB만 허용한다. 범위 밖 값(예: 201, 1024)은 200으로 클램프하지 않고 경고 후 20MB로 복귀한다.

설정이 20MB를 초과할 때 인증 파일 업로드(`documents`, `intake-zip`, `intake-zip-stream`, `parse-file`, 원재료 증빙·라벨)의 수신부터 응답 종료까지 **프로세스당 동시 2건**으로 제한한다. 초과 요청은 본문을 읽기 전에 `429 BUSY`, `Retry-After: 5`로 응답하므로 잠시 후 재시도한다. 실제 수신 본문도 원본 한도의 base64 길이 + 64KiB로 제한한다(Content-Length 누락/축소에도 적용). 기본 20MB 이하에서는 이 추가 미들웨어가 그대로 통과한다. 멀티워커는 워커마다 2건이며, 이 제한이 JSON/base64·DB 인라인 저장의 단일 요청 메모리 사용까지 없애지는 않는다.

nginx `client_max_body_size`는 **원본 한도 × 4/3 + JSON 여유**로 설정해야 한다. 원본 200MB 설정의 예시는 다음과 같다. 원본 한도와 같은 `200m`으로 두면 base64 요청 본문이 프록시에서 413으로 차단된다.

```nginx
client_max_body_size 280m;  # 원본 200MB → base64 약 267MB + 여유
```

압축 해제 방어는 업로드 상한과 독립적으로 유지한다. 기본 총/단일 해제 상한은 `GLHAC_ZIP_MAX_UNCOMPRESSED=200000000`바이트(약 190.7MiB), `GLHAC_ZIP_MAX_SINGLE_FILE`은 같은 값이며, 엔트리 200개·압축비 100·중첩 깊이 2 제한도 유지한다. 해제 기한은 `GLHAC_ARCHIVE_DEADLINE=300`초, 전체 처리 기한은 `GLHAC_INTAKE_TOTAL_DEADLINE=1800`초다. 업로드 한도를 200MB로 올려도 이러한 방어를 자동으로 늘리지 않으므로 압축 해제 결과가 상한을 넘는 묶음은 별도로 나누어야 한다.

기동 시 검증 큐를 준비한 뒤 자동 파싱 큐를 시작하고, 미종결 케이스의 `confidence IS NULL` 및 원본이 있는 문서를 오래된 순(`created_at`, `document_id`)으로 최대 500건 복구한다. 조회는 ID·유형만 가져오고 기존 `_autoparse_inflight`로 프로세스 내 중복 투입을 막는다. 미분류 문서는 다시 분류하고, 지정된 유형은 보존한다. 분석 완료 문서는 재기동 때 제외되며 완료 전 다시 중단된 문서는 다음 기동에서 재시도한다. `GLHAC_AUTOPARSE=0`이면 복구하지 않는다. 500건 초과 잔여분은 다음 기동 또는 기존 `reprocess-pending`으로 투입한다. 같은 메모리 큐를 쓰는 일반판에도 동일한 유실 버그가 있어 공통 기동 경로에 적용한다.

담당자는 기존 계정의 역할이 `auditor` 또는 `admin`이면 유효하다. 미설정·미존재 또는 그 외 역할(`applicant`, `consultant` 등)이면 시작 시 `PE_REVIEWER_NOT_CONFIGURED` 경고(`existing auditor or admin`)를 남기고, 서류 분석 후 신청 요청은 `503 {"code":"PE_REVIEWER_NOT_CONFIGURED"}`를 반환한다. 자동 파싱·검증은 기존 `GLHAC_AUTOPARSE`, `GLHAC_DOC_VERIFY` 설정과 워커를 사용한다.

## 기존 업로드·분석 API 확인

전용판 필수 서류와 담당자 보완요청 선택지에서 `sjph_manual`을 제외한다. SJPH 매뉴얼은 사전심사 결과를 바탕으로 GLHAC가 본심사/컨설팅 단계에서 작성하는 산출물이므로 업체 체크리스트나 접수점검 메일에서 제출을 요구하지 않는다. 저장 호환을 위해 `factory_registration` 키는 유지하되, 전용판에서는 **생산 시설 증빙 / Production facility evidence / Bukti fasilitas produksi**으로 표시한다. 공장등록증, 식품 영업등록·신고·허가증, 화장품제조업 등록필증, 생산 시설 주소가 적힌 사업자등록증 중 하나를 안내한다.

근거: [PP 42/2024 제67~73조(BPJPH 원문)](https://jdih.halal.go.id/api/jdih/pdf?path=jdih%2Fdokumen%2F1770797380336_2024PP042.pdf#page=26)는 사업자 정보(NIB 또는 다른 사업 허가 서류), 제품명·종류, 제품·원재료 목록, 제품 가공 정보를 규정하고, 제73조는 시설 공동 사용 시 추가 자료를 다룬다. 이 조항들은 한국의 특정 서류인 공장등록증을 별도 필수 서류로 지정하지 않는다. 아래 대체 처리는 생산 시설 주소 확인을 위한 **전용판 접수 규칙**이며 인증 적합성 확정이 아니다.

- 인식된 `factory_registration` 서류가 있으면 충족한다. 일반 사업자등록증은 `nib_business_license`로 유지한다.
- 시설 증빙이 없어도 인식된 `nib_business_license`와 저장된 `c.address` 또는 `c.factory_address`가 있으면 **대체 충족(담당자 확인)**으로 표시한다. 업체 누락 액션과 관리자 미제출 필수서류 수에서 제외하며, 이 대체 상태 때문에 권고를 낮추지 않는다. 담당자 우선 확인에는 “생산 시설 증빙 없음 — 사업자등록증 주소가 실제 생산 시설인지 확인”을 한 줄 남긴다. 주소를 자동 확정하지 않는다.
- 둘 다 없으면 누락으로 처리하고 “생산 시설 주소를 확인할 수 있는 서류 하나를 올려 주세요(공장등록증, 영업등록·신고·허가증, 화장품제조업 등록필증 중 하나)”를 요청한다. 설명·상태·확인 및 요청 문구는 ko/en/id로 제공한다.

기존 `pe.draft`와 누락 수 스냅샷은 다시 쓰지 않는다. 새 분석/재제출 결과부터 적용하며 화면 서류명은 즉시 새 이름을 쓴다. 공용 `intake.doc_requirements`, 일반 제품 체크리스트·인테이크 결과와 분류 결과는 유지한다.
생산 시설 증빙의 서류 분류는 기존 경로(공용 규칙+AI)에 맡긴다.

국세청 안내문 뒤에 나타나는 한국 사업자등록증/등록증명 제목과 양식 항목도 공통 분류 규칙으로 인식한다. 전용판에서는 검증 완료(`ok`/`warn`) 후 동일한 잠금·소유권·원문 대조 규칙으로 자동 반영을 재시도한다. 제출 시에는 회사명이 미확정(`My Company`/빈 값)인 경우에만 저장된 등록증을 재시도하며, 검증 실패·유형 불일치 문서는 제외한다. 기존 실제 회사명과 번호 충돌은 자동 덮어쓰기하지 않는다. 메인 제품의 검증 후 반영 동작은 그대로다.

GLHAC `(Form.1) Client Intake Form` / `(Form.2) Facility Data Form`은 공통 `application_form` 유형으로 분류하고 명시 라벨을 결정론적으로 추출·검산한다. 병합 셀 반복은 제거하며 회사·연락처·PIC/CP·등록/제품유형·직원수·시설 주소는 기존 소유권 게이트를 통과한 빈 값만 채운다. 공급사/다른 제조업체 주소와 이미 입력한 값은 충돌 후보로 남긴다. Form 양식만으로 가입 직후의 미확정 소유권을 확정하지 않는다.

이미지 비전 분류 경로는 현재 없다. OCR 오류가 없는 이미지의 공백 제외 문자 수가 40 미만이면 기존 `product_photo` 유형을 사용하고 신뢰도 0.3/담당자 확인으로 표시한다. 등록증·공정도·운영기록 등으로 이미 식별된 문서와 사용자가 지정한 문서 유형은 유지한다. 사진만으로 제품을 새로 만들지 않으며, 파일명이 같은 케이스의 제품명/확인된 별칭과 정규화 후 하나로 일치할 때 연결한다(사진과 목록의 업로드 순서 무관). 빈 텍스트 PDF와 OCR 오류는 사진으로 전환하지 않는다. 이 분류·연결 개선은 공통 경로에 적용된다.

전용판 접수점검은 사진을 첨부물로 받고 미인식 파일은 “담당자가 확인합니다”로 표시한다. 미인식 파일의 재업로드 요청은 업체 메일에서 제외하고 담당자 초안에 남긴다. 빈 PDF/손상 파일 등 판독 불가 자료의 재제출 요청은 유지한다.

실제 `Form 3-10.xlsx`에는 Form.3(제품), Form.4(제품별 재료), Form.5(사용재료), Form.6~10(운영기록) 8개 시트가 있다. 원재료 정확도 보완에서 각 시트의 제목·헤더 첫 줄·번호열을 따로 읽도록 변경했다. Form.3의 제품과 명시된 국·영문 별칭을 추가하고 기존 Form.5 원재료 결과는 유지한다. Form.4의 추가 재료는 확인 후보로 보존하며 Form.6~10은 운영기록으로 구분한다. 실제 파일 재실행 및 한계는 [원재료 정확도 검증 보고](preassess_material_accuracy.md)에 기록했다. 제품 사진 연결은 여전히 제품/별칭과 파일명 일치 여부에 따른다.

정본 화면은 `app/static/v4/js/ent-apply-more.js`의 `App.entaUpload`, `ENTA_runBulk`, `ENTA_pollBulk`, `App.entaZip`이다.

| 용도 | 기존 API | 전용판 사용 |
|---|---|---|
| 개별 서류 업로드 | `POST /cases/{case_id}/documents` | 그대로 호출. `filename`, `file_b64`, 재시도용 `upload_id` 전송. 기존 `autoparse_enqueue`가 분석 시작 |
| 서류·분석 상태 조회 | `GET /cases/{case_id}/documents?lang=ko\|en\|id` | 그대로 폴링. `confidence`, `autoparse_queued`와 전용 상세의 검증 큐 상태를 함께 확인 |
| ZIP/RAR/7z 인테이크 | `POST /cases/{case_id}/intake-zip-stream` | 기존 `zip_b64` 및 SSE 결과 재사용 |
| 추출 후보 후속 확인 | `GET /cases/{case_id}/pending-extractions` | v4에서 사용. 전용판은 서버 내부 `_pending_extractions`를 초안 생성에 사용하므로 이 API는 열지 않음 |
| 원본 미리보기 | `GET /documents/{document_id}/file` | 기존 파일 API 재사용. 현재 담당자·소유 조직·admin 권한을 추가 확인 |

새 업로드·분석 엔드포인트는 만들지 않았다. v4 화면에서 부가 호출하는 체크리스트·계약·청구서·save-draft 경로도 전용 화면에는 필요 없어 허용하지 않는다.

## 저장 및 검토 흐름

- 케이스 생성은 기존 `create_case`를 직접 호출한다. 신청자의 토큰 조직을 사용한다.
- 제출은 기존 케이스 잠금 안에서 분석 완료를 확인하고 `ops.auditor_assigned`를 기록한다. payload는 기존 배정과 같은 `auditor_id`, `auditor_name`이다. 같은 담당자 배정은 중복 기록하지 않는다. 업무량·데모 계정 제한과 공동 오디터 자동배정은 호출하지 않는다.
- 문서 판독 문제 집계, `aggregate_document_fields`, `_pending_extractions`, 원재료 기존 판정, 성적서 정량 판정을 재사용한다. 모의심사 전용 `_mock_ai_report_build`의 HPAS 생성·모의심사 섹션은 호출하지 않는다. `PREASSESS_SECTIONS`의 3섹션과 ready/supplement/reject 권고·근거를 `pe.draft` 이벤트로 저장한다.
- suspect 후보는 원문과 의심 사유를 유지하고 `needs_confirmation`, `확인 필요`로 표시한다. 초안 생성은 문서·원재료를 변경하거나 후보를 삭제하지 않는다.
- 담당자 알림은 기존 `_notify`로 만들며 `role`은 담당자의 실제 역할(`auditor` 또는 `admin`), `recipient_user_id`는 담당자 ID로 지정한다. 지정 담당자 본인의 화면 "알림" 버튼에서 새 신청을 확인할 수 있다. 목록 제목은 admin에게도 "배정된 신청"으로 표시하며, admin의 전체 케이스 열람·확정 권한은 유지한다.
- 업체 응답에는 미확정 초안 필드 자체를 넣지 않는다. 현재 초안에 연결된 `pe.finalized`만 공개하며, 재제출하면 다시 `in_review`가 된다. 이전 보완요청 이력은 보존한다.
- 전용판은 2인확인 없이 지정 담당자 1명 또는 admin의 finalize 한 번으로 즉시 업체에 공개한다. `finalize → _do_preassess_review`를 직접 호출하고, 그 안에서 케이스 잠금·`validate_finalization`·`record_finalization`을 유지한다. 일반 `/cases/{id}/preassess/review`의 `_two_person_gate`는 그대로다. 공용 `_do_preassess_doc_request`를 추출하여 기존 요청과 전용판 확정이 같은 회차·알림 처리를 사용한다.
- 문서/원재료가 초안 작성 뒤 바뀌면 `DRAFT_OUTDATED`로 확정을 차단한다. 확정 전 초안은 업체에 공개되지 않으며 확정 즉시 결과와 보완요청을 공개한다.
- `pe.finalized`에 결과·3섹션·사유·보완요청·확정자·초안 ID를 저장한다. PDF는 기존 `_render_pdf_rich`와 동일한 폰트 처리를 사용하며, 미확정 PDF에는 모든 페이지에 `초안 / DRAFT` 워터마크를 넣는다.

## 허용 경로와 단일 담당자 확정

메서드와 전체 경로를 함께 검사한다. `/cases/*` 전체를 허용하지 않는다.

- `GET /health`, `/pe/*`, `/pre/*`
- 로그인·가입·로그아웃·토큰 갱신·비밀번호 변경·공개 OCR·아이디 중복확인·`/auth/me`
- 위 표의 업로드·폴링·압축 인테이크·원본 파일 API
- 알림 목록/미확인 수/읽음 처리, `/me/profile`, `/me/contact`

그 외 API는 `404 {"code":"NOT_IN_EDITION"}`이며 `/`, `/ui/*`는 `/pre/`로 이동한다. staff 가입, 컨설턴트 검색·초대코드 귀속·선택, handoff 로그인 경로는 차단한다. 일반 회원가입은 기존 applicant 가입만 사용한다.

전용판에는 2인확인이 없다. `GLHAC_TWO_PERSON=strict` 설정이나 기존 공동 오디터 배정 여부와 관계없이 지정 담당자 또는 admin이 즉시 확정한다. 공동 오디터 배정만으로 전용판 조회·확정 권한을 부여하지 않는다.

`/pe/approvals`와 승인·되돌리기 경로는 모두 404다. 화면의 승인 목록·버튼·대기 상태와 관련 3언어 키를 제거했다. 기존 승인 요청이 남아 있어도 전용판 업로드·제출을 막지 않는다. ready/reject 확정 뒤 업로드·제출 차단, supplement 보완 제출, 초안 변경 감지는 유지한다.

## 변경 파일

| 파일 | 변경 |
|---|---|
| `app/routers/preassess_edition.py` | 전용 API, 모드 제한, 권한, 집계, 제출·단일 확정·PDF·로고 |
| `app/routers/__init__.py` | 전용 라우터·미들웨어·정적 화면 등록 |
| `app/main.py` | 기존 보완요청 본체를 공용 함수로 추출 |
| `app/routers/governance_sign.py` | 전용판 직접 확정의 잠금·검증·저장을 유지하고 일반 경로의 2인확인 보존 |
| `app/static/preassess/index.html` | 독립 단일 페이지 |
| `app/static/preassess/app.js` | 로그인·가입, 목록, 업로드·분석 대기, 초안 검토, 보완·결과·PDF |
| `app/static/preassess/core.js` | 상태 분기, escape, 분석 대기·보완항목 변환 |
| `app/static/preassess/i18n.json` | KO/EN/ID 공통 문구 사전 |
| `app/static/preassess/style.css` | 독립 반응형 화면 스타일 |
| `tests/test_preassess_edition.py` | API·권한·동시 제출/확정·PDF·전용판 단일 확정/일반 2인확인·suspect 회귀와 Node 검사 호출 |
| `tests/preassess_edition.test.cjs` | escape·사전·상태·실제 프런트 DOM/비동기 제출 검사 |
| `tests/test_axis_d2_workflow.py` | 신규 전용 경로도 모드를 켠 상태로 기존 종결 가드 전수 검사 |
| `tests/run_isolated.sh` | 임시 로그도 `TMPDIR`를 존중하여 작업 폴더 안에 저장 |
| `docs/preassess_edition.md` | 이 보고서 |

최초 구현에서는 DB 테이블·컬럼, 기존 v4 코드, 기존 PDF 렌더러를 변경하지 않았다. 아래 1차 재수정에서 공용 PDF 렌더러에 전용판용 폰트·리터럴 텍스트 옵션을 추가했다. DB 테이블·컬럼과 v4 화면은 유지하며, 별도 허용목록 JSON 갱신은 필요 없었다.

## 최초 구현 검증 기록

아래는 변경 전 이력이다. 현재 동작과 최종 검증은 문서 끝의 최종 수정 절을 따른다.

코드 생성은 지정된 cli-v2를 `--dry`로 먼저 호출했다. Port 1에서 API 키 미설정 HTTP 401 및 `[REJECT] Done`이 발생하여, 제공된 AGENTS 지침의 실패 시 fallback 규칙으로 직접 구현했다.

브라우저 시각 검증은 환경 제약으로 실행하지 못했다. Playwright Chromium은 macOS sandbox의 `bootstrap_check_in ... Permission denied (1100)`로 실행이 차단됐고, CUA는 `The browser access host is unavailable`을 반환했다. 대신 실제 SPA 코드를 DOM/가짜 전송 계층에서 실행하여 XSS 문자열 표시, 업로드/분석 완료 전 제출 방지, 담당자 수정값·불가 사유 필수 검사를 수행했다. 이 검사는 실제 브라우저의 CSS·드래그앤드롭·다운로드 동작 확인을 대체하지는 않는다.

PDF는 초안 및 KO/EN/ID 확정본을 생성하여 Poppler와 PyMuPDF로 렌더링했다. 한글, 기관명, 로고, 3섹션, 사유, 보완요청, 확정자·일시, 워터마크를 이미지로 확인했다. 산출물과 실행 로그는 Git에서 제외되는 `data/preassess-validation/`에 있다.

LLM 총평은 선택 사항이므로 생략했다. 분석 워커가 비활성화되거나 지연되면 완료를 가장하지 않고 제출을 대기/409 처리한다. 프런트는 최대 30분 대기 후 재시도를 안내한다. 로고는 서버 설정 URL만 받아 최대 2MB/1천만 픽셀의 디코딩 가능한 래스터 이미지로 제공하며, 실패하면 기관명만 표시하고 서버에 경고를 남긴다.

실행 명령과 출력 요약은 다음과 같다. Python 실행에는 `TMPDIR="$PWD/data/preassess-validation"`, `PYTHONDONTWRITEBYTECODE=1`을 함께 적용했다.

```text
$ PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871
──────── 파일 212 · 통과 212 · 실패 0 ────────
전 파일 통과 ✅
▶ 정식 흐름 서버(:8870) — e2e_srs_cycle
PASS 133 / FAIL 0
──────── 격리 실행 rc=0 · 정식 흐름 SRS rc=0 ────────

$ /Users/dany/glhac-wt-residual/.venv/bin/python -m pytest tests/test_preassess_edition.py -q
44 passed, 8 warnings in 8.79s

$ node --test tests/preassess_edition.test.cjs
ℹ tests 9
ℹ suites 0
ℹ pass 9
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0

$ git diff --check
(출력 없음, exit 0)
```

최종 승인 목록 권한 보강 뒤 신규 Python 44개와 Node 9개를 재실행했다. 경고 8건은 PyMuPDF/Starlette/FastAPI의 deprecation 경고이며 테스트 실패는 없다. 전체 CI의 일반 서버에서는 정식 흐름 SRS를 의도적으로 건너뛰고, 이어서 별도 `GLHAC_FORMAL_FLOW=1` 서버에서 133개를 실행·통과했다.

원문 로그: `data/preassess-validation/ci-local.log`, `edition-pytest.log`, `node-tests.log`. 검증용 서버는 종료했다.

## 1차 재수정 — 검수 A/B/C 반영 (2026-12-08)

이 절은 당시 검증 이력이다. 2인확인·승인 대기 관련 동작/테스트는 최종 요구사항 R로 교체되었다.

이 절은 위 최초 구현 보고 이후의 재수정 결과다. 기존 미커밋 변경 위에서 작업했으며 커밋·push·배포를 하지 않았다. 소스, 테스트, 로그와 PDF 검증 파일은 모두 `/Users/dany/glhac-wt-preassess-ed` 안에 저장했다.

지정된 cli-v2를 이번 요청으로 `--dry` 호출했으나 Port 1에서 API 키 미설정 HTTP 401, trace `e627cdaf`, `[REJECT] Done`으로 종료했다. 제공된 AGENTS의 실패 시 fallback 규칙에 따라 직접 수정했다.

### 항목별 수정 및 회귀 테스트

아래 경로는 저장소 루트 기준이다. Python 테스트는 `tests/test_preassess_edition.py`, Node 테스트는 `tests/preassess_edition.test.cjs`에 추가·수정했다.

| 항목 | 수정 파일:줄 | 테스트명 / 검증 내용 | 결과 |
|---|---|---|---|
| A1 | `app/routers/preassess_edition.py:242`, `:89`, `:440`; `app/main.py:101`, `:172` | `test_final_results_block_submit_and_both_uploads_after_lock`(ready/reject × submit/documents/intake-zip-stream), `test_upload_rechecks_finalization_at_write_boundary`, `test_upload_and_resubmit_remain_available_before_terminal_verdict`, 기존 `test_finalize_validation_and_supplement_resubmit`, `test_submit_guards_then_idempotent_assignment_and_new_drafts` | 통과. 잠금 뒤 최신 확정 상태 확인, 저장 직전 경합도 재검사. supplement/in_review 재제출 유지 |
| A2 | `app/routers/governance_sign.py:94` | `test_approval_locks_before_validation_and_blocks_uploads` | 통과. 실제 approve API에서 lock → validate 순서 검사 |
| A3 | `app/routers/preassess_edition.py:120` | `test_middleware_rejects_ambiguous_segments_before_routing` | 통과. dot/dotdot/빈 세그먼트, 단일·이중 퍼센트 인코딩, root prefix 조합을 raw ASGI scope로 검사 |
| A4 | `app/routers/preassess_edition.py:465`, `:505` | `test_document_requests_are_bounded_and_minimized`; Node `supplement rows preserve custom names and emit only bounded public fields` | 통과. ready/reject 빈 배열, supplement 50개 상한·두 키만 저장·100/1000자 제한 |
| A5 / C2 | `app/routers/preassess_edition.py:74`, `:419` | `test_empty_organization_cannot_list_or_access_cases` | 통과. 빈 문자열/None/누락 조직은 빈 목록·접근 거절 |
| B1 | `app/routers/preassess_edition.py:477`; `app/static/preassess/app.js:38`, `:411`; `app/static/preassess/core.js:32`; `app/static/preassess/i18n.json:102`(KO), `:233`(EN), `:364`(ID) | `test_ready_requires_every_section_ok`(각 3섹션), `test_checker_revalidates_section_consistency`; Node `real ${lang} UI prevents inconsistent ready then accepts all three corrected sections`(KO/EN/ID) | 통과. 직접 확정·2인승인·프런트 모두 검사, 오류는 422 SECTIONS_NOT_OK |
| B2 | `app/main.py:12090`; `app/routers/preassess_edition.py:628`, `:640` | `test_pdf_revision_table_labels_spacing_and_metadata`(3언어 × 3판정), `test_report_timezone_is_configurable_to_minute`, `test_report_long_section_comments_continue_on_pages`; PDF 이미지 확인 | 통과. 정상 글자 폭, 표, 분 단위 일시, 빈 의견의 별도 행/대시 생략, 빈 보완 제목 생략, 짧은 문서번호·해시 메타데이터 |
| B3 | `app/static/preassess/core.js:33`; `app/static/preassess/app.js:146`, `:235` | Node `dates use configured local time to minutes including fractional offsets and date rollover`, `applicant result and history resolve document labels without exposing internal codes` | 통과. 목록·결과에 설정 시간대 적용, 초·마이크로초·원시 T 문자열 제거 |
| B4 | `app/routers/preassess_edition.py:207`, `:640`; `app/static/preassess/app.js:223`, `:426`; `app/static/preassess/core.js:24`, `:29` | `test_config_static_auth_personal_and_redirects`, `test_pdf_revision_table_labels_spacing_and_metadata`; Node `real ${lang} request rows use labels, support custom names and publish labels`, `applicant result and history resolve document labels without exposing internal codes` | 통과. 기존 도메인 DOC 사전 드롭다운·기타 자유입력, 업체 화면·이력·PDF 언어별 라벨 |
| B5 | `app/intake.py:4006`, `:4019`; `app/routers/preassess_edition.py:274`; `app/static/preassess/app.js:368` | `test_draft_groups_suspects_retains_blank_and_cleans_process_delimiters`, `test_suspect_candidates_are_retained_without_mutating_sources`; Node `real material UI separates suspects, retains placeholder and presents translated risk badges` | 통과. 실제 원재료와 suspect 분리, 위험·국가/회사/인증번호/빈값 배지, `-` 및 빈 문자열 보존, 원본 불변 |
| B6 | `app/routers/preassess_edition.py:344` | `test_draft_groups_suspects_retains_blank_and_cleans_process_delimiters`; Node 원재료/공정 표시 테스트 | 통과. 앞뒤 파이프·빈 표 셀 제거, 내부 셀은 ` · `로 연결 |
| B7 | `app/static/preassess/app.js:239`; `app/static/preassess/style.css:5`; `app/static/preassess/i18n.json:126`, `:257`, `:388` | Node `real ${lang} file chooser uses a hidden native input and translated selection count`(KO/EN/ID) | 통과. native input 숨김, 번역 버튼·미선택 안내·선택 개수 표시 |
| C1 | `app/routers/preassess_edition.py:382`, `:242`; `app/static/preassess/core.js:10`; `app/static/preassess/app.js:194` | `test_changed_documents_expose_resubmission_and_clear_after_submit`, `test_upload_endpoint_is_reused_and_finalize_rejects_stale_document`, `test_approval_locks_before_validation_and_blocks_uploads`; Node `real stale-draft applicant UI exposes resubmit and reviewer UI waits for new draft`, `real pending-approval UI hides uploads even if the draft is outdated` | 통과. 업체 재제출·담당자 대기 안내, 승인 대기 중 양 업로드 API 409 APPROVAL_PENDING |
| C3 | `app/routers/preassess_edition.py:159` | `test_registration_body_bound_checks_headers_before_reading_and_counts_chunks`, `test_signup_with_two_megabyte_business_document_succeeds` | 통과. Content-Length 선검사, 누락/축소/잘못된 헤더에도 스트리밍 상한 적용, 실제 2MiB 첨부 보존·가입 성공 |
| C4 | `app/main.py:12108`; `app/routers/preassess_edition.py:640` | `test_pdf_html_shaping_escapes_title_heading_kv_and_table`, `test_pdf_revision_table_labels_spacing_and_metadata` | 통과. org/title·heading·kv·para·table HTML 셰이핑 입력 escape, 확정 섹션은 section_ok/section_issue |
| C5 | `app/routers/preassess_edition.py:120`, `:574`, `:585` | `test_middleware_uses_route_path_under_edition_named_root`, `test_logo_retries_failure_and_caches_only_success`, `test_logo_checks_header_dimensions_before_decoding` | 통과. get_route_path 기준, 실패 로고 재시도, 이미지 헤더 크기 확인 후 디코딩 |

### PDF 이미지 검증

기존 운영 재무 PDF와 공용 rich PDF는 PyMuPDF의 `korea` 폰트를 사용한다. 같은 폰트를 유지하면서 전용판 호출에 한해 `fitz.Font("korea").buffer`를 `pe-korea` 이름으로 명시 등록하고 실제 glyph advance로 줄 너비를 계산했다. 별칭으로 찍었을 때 414pt였던 재현 문장 `사전심사 결과서 Pre-assessment`가 명시 등록 시 약 262.6pt로 정상화됐다. 자동 검사도 출력 bbox와 폰트의 실제 text_length가 0.2pt 이내로 일치하는지 확인한다. 공용 렌더러의 기존 호출은 기본 인자를 유지한다.

- KO/EN/ID × ready/reject/supplement 총 9개 PDF와 PyMuPDF 이미지 생성: `data/preassess-revision/{판정}-{언어}.pdf`, `{판정}-{언어}-1.png`.
- ready 3언어를 Poppler로도 별도 렌더링: `data/preassess-revision/ready-{언어}-poppler.png`.
- KO/EN/ID ready 이미지를 두 렌더러에서 확인했다. 한글·영문·인니어 자간 정상, 표 셀 겹침 없음, 일시는 `2026-12-08 10:50 (UTC+9)`, 별도 빈 의견 행/대시·빈 보완 항목 제목 없음, 하단은 짧은 문서번호만 표시한다.
- KO reject 이미지에서 `확인·보완 필요` 섹션 판정을 확인했고, ID supplement 이미지에서 `Sertifikat halal pemasok` 라벨을 확인했다. 코드 `halal_certificate`는 표시되지 않는다.
- 긴 섹션 의견도 여러 페이지에 걸쳐 이어지며 표 머리글을 반복한다. 6천 자 의견의 마지막 문구까지 보존되고 페이지 밖으로 잘리지 않는지 회귀 검사했다.
- 전체 SHA-256은 PDF `keywords` 메타데이터에 `sha256:…`로 보존한다. `subject`에는 문서번호를 저장한다.
- `PE Co <script>`는 escape 회귀용 업체명이며 PDF에서 문자 그대로 표시되는 것을 확인했다.

```sh
# 결과서와 화면에서 사용하는 기관 시간대. IANA 시간대명, 기본값 Asia/Seoul.
GLHAC_PE_TZ=Asia/Seoul
# 예: Asia/Jakarta, Asia/Kolkata, America/New_York
```

가입 본문 상한은 `_PUBLIC_UPLOAD_PATHS` 정책을 따른다. `/auth/register`는 사업자등록증 첨부가 있으므로 일반 공개 인증 요청의 64KiB 대신 업로드용 상한(20MiB 원본의 base64 크기 + 64KiB)을 적용한다. 전용판도 같은 상한을 사용하여 기존 미들웨어보다 먼저 과다 버퍼링하지 않는다.

### 재수정 검증 실행 결과

```text
$ TMPDIR="$PWD/data/preassess-revision" PYTHONDONTWRITEBYTECODE=1 \
  GLHAC_PE_QA_DIR="$PWD/data/preassess-revision" \
  /Users/dany/glhac-wt-residual/.venv/bin/python -m pytest tests/test_preassess_edition.py -q
91 passed, 8 warnings in 20.26s

$ node --test tests/preassess_edition.test.cjs
24 tests / 24 pass / 0 fail
```

전체 CI도 212개 파일 모두 통과했으며 정식 흐름 SRS는 133 PASS / 0 FAIL이었다. 실행 종료 코드는 0이고 두 검증 서버는 종료했다. 신규 로그 위치는 `data/preassess-revision/pytest.log`, `node.log`, `ci-local.log`다. Python 경고 8건은 기존 PyMuPDF/Starlette/FastAPI deprecation 경고다. 화면 검증은 실제 SPA 코드를 실행한 DOM/전송 계층 회귀 테스트다. 실제 브라우저도 재시도했으나 CUA 브라우저 호스트가 `The browser access host is unavailable`을 반환하여 브라우저 시연은 완료하지 못했다.


```text
$ TMPDIR="$PWD/data/preassess-revision" PYTHONDONTWRITEBYTECODE=1 \
  PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871
──────── 파일 212 · 통과 212 · 실패 0 ────────
전 파일 통과 ✅
▶ 정식 흐름 서버(:8870) — e2e_srs_cycle
PASS 133 / FAIL 0
──────── 격리 실행 rc=0 · 정식 흐름 SRS rc=0 ────────
종료 코드: 0

$ git diff --check
(출력 없음, exit 0)
```

일반 서버에서 의도적으로 생략하는 정식 흐름 SRS는 이어서 `GLHAC_FORMAL_FLOW=1`인 별도 서버에서 실행되어 통과했다. 전체 CI에도 최종 전용판 91개 테스트와 그 안의 Node 24개 테스트가 포함됐다. 새 코드가 통과한 뒤 PDF 검증 파일만 최종 코드로 다시 생성했다. 긴 의견의 페이지 분할 이미지도 `data/preassess-revision/long-comments-{1,2,3}.png`에서 확인했다.

최종 PDF 재생성 검증: `python -m pytest tests/test_preassess_edition.py -q -k "pdf_revision_table_labels_spacing_and_metadata or report_long_section_comments"` — 10 passed / 81 deselected. 로그: `data/preassess-revision/pdf-final.log`.

## 최종 수정 — 요구사항 R 및 경미 결함 M1–M6 (2026-12-08)

기존 미커밋 변경을 유지하여 작업 폴더 안에서만 수정했다. 커밋·push는 하지 않았다. 지정 cli-v2 파이프라인을 `--dry`로 호출했으나 Port 1이 API 키 미설정 HTTP 401로 REJECT(trace `8a803230`)를 반환하여, 제공된 AGENTS의 실패 시 fallback 규칙으로 직접 수정했다.

- **R:** 전용판은 **2인확인 없음**. 지정 담당자 또는 admin의 finalize 한 번으로 결과·보완요청·PDF를 즉시 공개한다. `_do_preassess_review` 내부 잠금 → 검증 → 저장을 유지하며, 일반 경로의 2인확인은 변경하지 않았다. 전용판 승인 API/화면/대기 차단/공동 오디터 권한과 불용 3언어 키를 제거했다.
- **M1:** 기타 선택 시 `custom` 직접입력이 필요하다. 프런트에서 빈값을 차단하고 백엔드는 422 `CUSTOM_REQUIRED`를 반환한다. 저장할 때 직접입력을 문서명으로 정규화하여 공개 필드는 기존 `doc_type`, `note` 두 개만 유지한다. 기존 데이터의 `doc_type=other`는 기타/Other/Lainnya로 표시한다.
- **M2:** `GLHAC_PE_TZ`를 ZoneInfo로 검증한다. 미설정·빈값·잘못된 값은 Asia/Seoul을 사용하며 화면도 Intl 예외를 잡아 같은 시간대로 복구한다.
- **M3:** 초안 PDF suspect의 None/빈 문자열은 각 언어의 `empty_value`로 표시하고 `-` 원문은 보존한다.
- **M4:** 케이스 상세의 `scheme`과 `request_doc_types`로 선택 목록을 구성한다. 제품 인증에서는 물류 전용 4종을 제외하며, 물류는 서비스 범위별 서류와 품질 인증서를 제공한다. 기타는 맨 끝에 한 번만 나온다.
- **M5:** 원재료명·할랄 인증번호 헤더가 명확한 같은 표 행만 연결한다. 원재료에 `인증번호 기재됨(확인 필요)` 및 번호를 표시하고 `할랄인증 없음` 배지를 제거한다. 번호는 suspect에도 보존한다. 원본 필드·기존 원재료 판정·증빙 상태는 바꾸지 않으며 인증 유효성은 판정하지 않는다. 모호한 복수 이름/번호 열은 자동 연결하지 않는다.
- **M6:** 전용판 PDF의 제목·결과 라벨·본문·표가 너비 계산에 쓰는 동일한 `fitz.Font` 객체를 TextWriter로 사용한다. 일반 PDF 호출의 기본 렌더링은 유지한다.

운영 설정은 문서 상단 예시를 사용한다. 공동 오디터 배정이나 TWO_PERSON 설정은 전용판 운영에 필요하지 않다. 환경을 공유하는 일반판을 위해 `GLHAC_TWO_PERSON=strict`를 유지해도 전용판 확정 동작에는 영향이 없다. 시간대는 `Asia/Seoul`, `Asia/Jakarta`, `Asia/Kolkata`, `America/New_York` 등 유효한 IANA 이름을 지정할 수 있다.

### 최종 항목별 변경 및 테스트

아래 경로는 저장소 루트 기준이다. Python 테스트 파일은 `tests/test_preassess_edition.py`, 프런트 테스트 파일은 `tests/preassess_edition.test.cjs`다.

| 항목 | 수정 파일:줄 | 회귀 테스트 및 결과 |
|---|---|---|
| R | `app/routers/preassess_edition.py:74`, `:254`, `:418`, `:455`, `:540`; `app/routers/governance_sign.py:89`; `app/static/preassess/app.js:126`, `:380`; `app/static/preassess/core.js:10`; `app/static/preassess/i18n.json:1` | Python `:258` strict/공동 오디터 유무 × reviewer/admin × 3판정 즉시 공개, `:281` 일반 경로 2인확인 유지, `:302` 승인 API 404, `:321` 공동 오디터 권한 없음, `:405` lock→validate→record, `:435` 동시 확정 1회, `:841` 이전 승인 요청이 있어도 업로드/제출 가능. Node `:16` 불용 키 제거·3언어 키 일치, `:275` 승인 API 호출 없이 즉시 결과 표시. 모두 통과 |
| M1 | `app/routers/preassess_edition.py:218`, `:561`; `app/static/preassess/core.js:24`, `:33`; `app/static/preassess/app.js:37`, `:429`; `app/static/preassess/i18n.json:126`, `:253`, `:380` | Python `:727` 누락/빈값/공백/비문자 custom 422, `:737` 길이 제한·공개 필드 최소화·기타 번역. Node `:226` KO/EN/ID 빈 입력 차단 및 입력 후 제출, `:305` 기존 other 라벨. 모두 통과 |
| M2 | `app/routers/preassess_edition.py:195`, `:207`, `:635`; `app/static/preassess/core.js:39` | Python `:749` 빈값·잘못된 시간대 설정 및 PDF 폴백, 기존 `:594` 정상 시간대. Node `:199` 잘못된 값/빈값/미설정 폴백·분 단위·날짜 경계. 모두 통과 |
| M3 | `app/routers/preassess_edition.py:697` | Python `:761` 3언어 PDF None/빈 문자열 라벨 및 `-`/숫자 원문, Node `:335` 화면 동일 표시. 모두 통과 |
| M4 | `app/routers/preassess_edition.py:226`, `:429`; `app/static/preassess/core.js:37`; `app/static/preassess/app.js:414` | Python `:778` product/logistics/유통 범위별 목록·현지화 기타 1개, Node `:321` 케이스 목록 반영·기타 맨 끝 1개. 모두 통과 |
| M5 | `app/intake.py:1502`, `:4064`, `:4079`; `app/routers/preassess_edition.py:317`, `:350`, `:687`; `app/static/preassess/app.js:352`; `app/static/preassess/i18n.json:127`, `:254`, `:381` | Python `:801` KO/EN/ID 인증번호 헤더·파이프/탭/CSV·인접 행 오연결 방지·번호 suspect 보존·원본/판정 불변·PDF, `:866` 두 열 표·다른 인증 종류/자리표시자/비정형 문장 미연결. Node `:335` 3언어 번호 배지 및 suspect 유지. 모두 통과 |
| M6 | `app/main.py:12108` | Python `:602` KO/EN/ID × 3판정에서 기관명/결과서 제목/결과 라벨/본문의 동일 폰트 및 실제 폭 검사(오차 <0.2pt). 긴 의견 페이지 나눔·Arabic literal 회귀도 통과. Poppler와 PyMuPDF 이미지 확인 완료 |

```text
$ TMPDIR="$PWD/data/preassess-final" PYTHONDONTWRITEBYTECODE=1 \
  GLHAC_PE_QA_DIR="$PWD/data/preassess-final" \
  /Users/dany/glhac-wt-residual/.venv/bin/python -m pytest tests/test_preassess_edition.py -q
141 passed, 8 warnings in 42.46s

$ node --test tests/preassess_edition.test.cjs
28 tests / 28 pass / 0 fail
```

PDF 결과물은 `data/preassess-final/{ready,reject,supplement}-{ko,en,id}.pdf`와 각 페이지 PNG에 저장했다. KO 적합, EN 불가, ID 보완 결과를 Poppler로도 렌더링하여 확인했다. 한글 제목·결과 라벨·본문과 3언어 표에 글자 깨짐·겹침·잘림이 없다. 화면 회귀는 실제 SPA를 DOM/전송 하네스에서 실행한 검사이며 실제 브라우저에서 수행한 검사는 아니다. Python 경고 8건은 기존 PyMuPDF/Starlette/FastAPI deprecation 경고다.

```text
$ TMPDIR="$PWD/data/preassess-final" PYTHONDONTWRITEBYTECODE=1 \
  PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871
──────── 파일 212 · 통과 212 · 실패 0 ────────
전 파일 통과 ✅
▶ 정식 흐름 서버(:8870) — e2e_srs_cycle
PASS 133 / FAIL 0
──────── 격리 실행 rc=0 · 정식 흐름 SRS rc=0 ────────
종료 코드: 0

$ git diff --check
(출력 없음, exit 0)
```

전체 CI에는 최종 `tests/test_preassess_edition.py` 141개와 그 안에서 호출하는 Node 28개 검사도 포함된다. 마지막에 추가한 숫자형 suspect 보존 검사까지 통과했다. 일반 서버에서 생략되는 정식 흐름 SRS는 `GLHAC_FORMAL_FLOW=1` 별도 서버에서 133개 모두 실행·통과했다.

로그는 `data/preassess-final/pytest.log`, `node.log`, `ci-local.log`다. 검증용 8871/8870 서버는 종료했다. 변경 요약·운영 설정·항목별 수정 위치와 테스트 결과를 이 절에 반영했으며 작업 폴더 밖 수정·커밋·push는 하지 않았다.

## 접수 점검 결과와 업체 이메일 자동 통보

전용판의 `POST /pe/cases/{case_id}/submit`은 기존 업로드 분석이 끝나고 담당자 배정·`pe.draft`를 저장한 뒤 접수 점검 이메일을 백그라운드에서 한 번 보낸다. 파일별 업로드나 상세 조회는 이메일을 보내지 않는다. 신규 OCR·분류·LLM 호출은 없다.

`_intake_sources`가 기존 초안과 `_intake_check(db, c, lang)`의 문서·원재료·확인 대기 후보 경로를 공유한다. 점검 결과에는 파일명·서류 종류·인식/미인식/판독 실패, 실제 저장된 업체정보의 입력/빈칸, 등록 원재료와 인증서 번호 연결 여부, 확인 필요 후보의 사람말 사유, 필수 서류 누락, 업체 할 일만 들어간다. 필수 서류는 가입 간소화 작업의 체크리스트를 그대로 사용하며 사업자등록증을 포함한다. 업체 전화번호는 자동 입력의 실제 저장 위치인 `CaseApplication.profile_ext.office_phone`도 표시한다.

원재료의 `cert_no`, 인증서 문서의 `material_id`, `MaterialEvidenceLink`와 인증서 본문 제품명의 정확한 일치를 읽는다. 번호·발급기관 연결은 접수 사실이며 인증 유효성 판정이 아니다. 동의어를 한 행으로 묶고 제품 원재료·포장재·제조보조 그룹 및 원래 표기를 보존한다. 저위험 후보에는 일괄 인증서 제출을 요구하지 않고, 동물유래 가능·알코올·미확인 성분은 확인 대상으로 유지한다. 원재료가 아닌 것으로 의심되는 후보도 삭제하지 않고 담당자 화면에 원문과 확인 사유를 보존한다. `screen_result`, `screen_status`, 정량 판정, 초안 권고·결론·근거는 업체용 점검 결과와 메일에 넣지 않는다. 업체 할 일이 없을 때만 `ok=true`다.

점검 결과는 제출 시 3개 언어 스냅샷으로 `pe.draft.intake_checks`에 저장한다. `GET /pe/cases/{case_id}?lang=ko|en|id`는 해당 언어의 `intake_check`와 최신 `intake_notice`를 반환한다. 제출 전에는 점검 결과가 없다. 재업로드 후 재제출하면 스냅샷을 갱신한다. 기존 업체/담당자 권한 검사를 그대로 적용하며 업체에는 초안을 노출하지 않는다. 통보 요약은 상태·언어·보완 개수·시간·이벤트 ID만 공개하고 수신 주소·SMTP 정보는 공개하지 않는다.

수신 주소는 가입 시 저장한 **`Org.profile_ext.company_email`**이다. 추출 서류의 이메일이나 담당자 이메일로 대체하지 않는다. 요청 JSON의 `lang`을 우선 사용하고, 생략하면 `GLHAC_PE_DEFAULT_LANG`을 사용한다(지원되지 않는 기본값은 KO). 제목과 본문은 서버에서 `app/static/preassess/i18n.json`의 KO/EN/ID 문구로 구성한다. 제목은 `[{기관명}] 사전심사 접수 점검 결과 - {케이스번호}`이며 `app/mail_delivery.py`로 **text/plain**을 보낸다. 공용 메일의 기존 `[GL-HAC]` 제목 접두사와 HTML 발송 기본 동작은 유지된다.

정상 접수 메일에는 담당자 검토 안내와 등록 원재료 요약을 넣는다. 보완 메일에는 누락·판독 실패·종류 미인식·원재료 확인 항목을 번호 목록으로 적고 신청 화면에서 자료를 다시 올린 뒤 제출하도록 안내한다. `GLHAC_PE_PUBLIC_URL`이 있으면 그 주소를 그대로 넣고, 없으면 링크를 생략한다.

```sh
GLHAC_EDITION=preassess
GLHAC_PE_ORG_NAME="접수기관"
GLHAC_PE_DEFAULT_LANG=ko       # ko / en / id
GLHAC_PE_PUBLIC_URL=https://example.org/pre/  # 선택: 업체 접속 주소
GLHAC_SMTP_HOST=smtp.example.org
GLHAC_SMTP_FROM=notice@example.org          # 없으면 GLHAC_SMTP_USER 사용
GLHAC_SMTP_PORT=587                         # 기본 587 STARTTLS, 465는 SMTP SSL
GLHAC_SMTP_USER=notice@example.org          # SMTP 인증이 필요한 경우
GLHAC_SMTP_PASS=your-smtp-password          # USER와 PASS가 모두 있을 때 로그인
```

`WorkflowEvent(action="pe.intake_notice")`에 `to`, `lang`, `ok`, `action_count`, `content_hash`, `status`를 기록한다. 상태는 `sent`, `failed`, `skipped_no_smtp`, `skipped_no_email`이다. 같은 케이스에 같은 수신 주소·언어·제목·본문 해시가 이미 `sent`이면 재발송하지 않는다. 내용이 바뀌거나 앞선 발송이 실패/생략된 경우 다음 제출에서 다시 시도한다. 별도 DB 세션의 기존 케이스 잠금으로 동시 제출 중복 발송을 막으며, SMTP 미설정·발송 예외는 제출 응답이나 초안 저장을 실패시키지 않는다. 자동 재시도 스케줄은 없으며 재제출 시 재시도한다.

업체 화면에는 `접수 점검 결과` 카드와 발송/미발송 사유를 표시한다. 보완 항목이 있으면 담당자 확정 전에도 업로드·재제출이 가능하다. 담당자는 `업체에 자동 점검 통보 발송됨(보완 n건)`을 확인할 수 있다. 상태 갱신을 폴링하고 언어 변경 시 해당 언어 스냅샷을 다시 읽는다. 모든 값은 기존 `textContent` 렌더링을 유지하며 파일명·업체명·원재료명에 HTML이 있어도 문자로 표시한다. ready/reject 확정 뒤 수정 차단은 유지한다.

`GLHAC_EDITION`이 꺼져 있으면 기존 경로·가입·업로드 흐름을 그대로 사용하고 이 이메일은 보내지 않는다. 코드 생성은 지정 cli-v2를 호출했으나 Port 1에서 API 키 미설정 HTTP 401 / REJECT(trace `22f17f8b`)로 실패하여, 제공된 지침의 fallback에 따라 구현했다. 커밋하지 않았다.

### 접수 점검 통보 검증 결과

신규 서버 테스트 19개는 정상/보완 KO·EN·ID 메일, 가입 이메일 사용, 미확정 판정 비노출, 파일 판독 실패·종류 미인식, 모든 suspect 후보 보존, 인증서 N:M 연결, 동일 내용·동시 제출 중복 방지, 변경 내용 재발송, SMTP 미설정·이메일 없음·발송 예외와 재시도, 커밋 뒤 백그라운드 예약, 언어 기본값, 타 업체 접근 차단, 업로드 시 미발송, 전용판 비활성 동작과 공용 메일 호환성을 검사한다. 프런트 신규 테스트 10개는 KO·EN·ID 카드, `<script>` 파일명·업체명·원재료명 XSS, 발송 사유·폴링, 담당자 안내, 언어 전환, 보완 재제출, 종결 상태 수정 차단을 검사한다. 실제 외부 이메일은 보내지 않고 `monkeypatch`로 가로챘다.

첫 전체 CI에서 공용 예약 필드 정책 검사 1건이 실패했다. 오류 확인에 사용했던 비표준 키를 제거하고 실제 인테이크의 `_ocr_error`(CORRUPT 등)를 재사용하도록 수정했다. 해당 정책 검사 단독 실행과 전용판 전체 테스트를 통과한 뒤, 전체 CI를 처음부터 다시 실행해 모두 통과했다. 기존 미커밋 작업을 되돌리거나 커밋하지 않았다.

```text
$ PYTHONDONTWRITEBYTECODE=1 /Users/dany/glhac-wt-residual/.venv/bin/python -m pytest tests/test_preassess_edition.py -q
208 passed, 8 warnings in 54.25s

$ node --test tests/preassess_edition.test.cjs
ℹ tests 54
ℹ suites 0
ℹ pass 54
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 156.544625

$ PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871
──────── 파일 214 · 통과 214 · 실패 0 ────────
전 파일 통과 ✅
▶ 정식 흐름 서버(:8870) — e2e_srs_cycle
PASS 133 / FAIL 0
──────── 격리 실행 rc=0 · 정식 흐름 SRS rc=0 ────────
종료 코드: 0
```

최종 원문 로그는 `data/preassess-intake-notice/{pytest,node,field-policy,ci-local}.log`, 첫 실행 로그는 `ci-local-initial.log`에 보존했다. 실제 `_intake_mail` 함수로 생성한 한국어 정상·보완 샘플은 같은 폴더의 `mail-normal-ko.txt`, `mail-supplement-ko.txt`다. 경고 8건은 기존 PyMuPDF/Starlette/FastAPI deprecation 경고이며, 검증용 8871/8870 서버는 종료했다. 화면 검증은 실제 SPA 코드를 실행하는 DOM/전송 하네스 테스트다.

## 2026-12-10 묶음 A 수정

기준 HEAD는 `0a1249d`이며 작업 시작 당시 워크트리는 깨끗했다. `GLHAC_UPLOAD_MAX_MB` 변경은 이 HEAD에 이미 포함되어 있고 보존했다. `app.js`와 `style.css`는 변경하지 않았다. cli-v2는 Port 1에서 API 키 누락 HTTP 401/REJECT(trace `95d46a12`)로 실패하여 지침에 허용된 fallback으로 구현했다. 커밋하지 않았다.

확정 원인은 `intake._title_lines`의 첫 3줄 제한과 `_apply_owned_autofill`의 본문 유형 재확인 게이트다. 실제 한국 등록증 PDF는 국세청 안내문이 먼저 추출되어 제목이 후보에서 빠졌다. 그 결과 AI 추출 필드는 정상이어도 `unconfirmed_document_type` 충돌로 보류되었다. `_verify_doc`은 추출값을 채우는 함수가 아니라 `_verify` 판정을 저장하는 함수였고, 성공 후 자동 반영 재시도도 없었다. 늦은 추출값이 저장된 뒤 검증하는 흐름과 기존 운영 케이스의 제출 복구 흐름을 각각 재현했다.

수정 전 재현 결과는 결함 1에서 7 failed / 6 passed, 결함 2에서 6 failed / 1 passed, 결함 3에서 16 failed / 1 passed였다. 원문은 `data/preassess-validation/batch-a/preassess-batch-a-defect{1,2,3}-red.log`에 있다. 수정 후 관련 검사, 프런트 77개, 공용 파서·소유권·저장 서비스 618개가 통과했다. 실파일은 검사에만 사용했고 테스트에는 합성 본문·메모리 생성 DOCX/JPEG만 사용했다.

메인 영향 범위: 국세청 본문 분류, 신규 `application_form`의 분류·추출·검산·소유권 기반 빈 값 채우기, 낮은 문자 수 이미지의 `product_photo` 분류와 제품명 연결은 공통이다. 기존 등록증 소유권 규칙, 전용판 OFF의 검증 후 반영, 공용 필수 서류는 유지한다. `origin/main 1c99df6`의 `doc_requirements`와 972개 조건을 대조했고, 빈 인테이크 및 기존 필수 서류가 모두 있는 인테이크의 전체 결과·체크리스트가 일치했다(`preassess-batch-a-origin.log`).

최종 CI는 `PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871`로 한 번 실행했다. 원문 결과는 파일 215 / 통과 211 / 실패 4, 격리 실행 rc=1, 정식 흐름 SRS 133 PASS / 0 FAIL(rc=0), 전체 종료 코드 1이다. 전체 원문과 종료 코드는 `data/preassess-validation/batch-a/ci-8871.log`, `ci-8871.exit`에 보관했다. 테스트 임시 디렉터리도 같은 작업 폴더로 분리했다.

CI에서 `test_intake_cost.py`, `test_no_ai_mode.py`, `test_parse_failures_screening.py`는 사진 추정이 파일명으로 식별한 문서를 덮는 회귀를 잡았다. `test_package_autofill.py`는 Form 제목 정규식이 20만 자 공백에서 지연되는 회귀를 잡았다. 기존 문서 분류와 명시 유형을 유지하고, 제목 비교 구간을 200자로 제한해 수정했다. 명시 유형 보존과 긴 공백의 추가 재현 4건도 수정 전 실패를 확인했다(`ci-followup-red.log`).

수정 후 실패 4개 파일 전체 1,583개, 새 파서 17개, 전용판 전체 354개로 총 1,954개 테스트가 통과했다. 프런트는 77개 통과했다. 요청대로 전체 CI는 다시 실행하지 않았으며, 후속 개별 실행은 `recheck-summary.log`, `recheck-*.log`, `recheck.exit`(0)에 남겼다. 8871/8870 테스트 서버는 종료했다.

## 2026-12-10 업로드 한도 재검수와 재시작 분석 복구

이번 변경의 작업 기준 HEAD는 `a83356b`다. 업로드 한도 도입 커밋 `0a1249d`의 Gemini 검수 원문을 읽고 아래 범위를 수정했다. 작업 시작 시 미커밋 변경은 없었으며 커밋하지 않았다. 지정 cli-v2 `--dry`는 Port 1 API 키 누락 HTTP 401/REJECT(trace `81571765`)로 실패하여 제공된 AGENTS의 fallback 규칙으로 수정했다.

공개 업로드 20MB 고정, 인증 업로드 1~200MB와 잘못된 값의 경고/20MB 복귀, 확장 한도에서만 동시 2건/수신 본문 제한, ZIP 두 경로의 디코드 후 재검사, 프런트 설정 fallback 및 413/429 안내를 반영했다. 기동 복구는 미분석 원본을 최대 500건 조회해 기존 큐로 넣는다. 일반판과 전용판에서 복구·완료·중복 방지·처리 중단 후 재기동을 검사했다. `origin/main 1c99df6`도 빈 메모리 큐만 시작하고 복구 조회가 없어 같은 버그이며, 공통 기동 경로 수정이 적절하다. 메인 소스 확인 원문은 `data/preassess-validation/upload-limit-review/main-recovery-source.txt`에 보존했다.

| 변경 파일:줄 | 내용 |
|---|---|
| `app/intake.py:34` | 환경변수 1~200MB 검증과 경고 후 20MB 복귀 |
| `app/main.py:208`, `:324`, `:841`, `:3214`, `:3303`, `:3398` | 확장 업로드 동시 2건/본문 보호, 공개 한도 분리, 디코드 전 길이 검사, 공개 OCR/가입 검증 |
| `app/main.py:1130`, `:8363`, `:9388`, `:9509` | 후속 검증 큐 준비, 기동 시 대기 문서 복구, ZIP 디코드 후 바이트 검사 |
| `app/static/preassess/app.js:9`, `:43`, `:55`, `:359`, `:541` | 설정 방어, 필요한 번역만 MB 치환, 응답 한도 우선, JSON/HTML 413 및 BUSY 처리 |
| `app/static/preassess/i18n.json:79`, `:274`, `:469` | 한국어·영어·인도네시아어 재시도 안내 |
| `tests/test_preassess_edition.py:134`, `:149` | 환경 범위, 실제 20/200MB 암호화 저장·다운로드, HTTP max+1바이트, 공개 21MB 및 축소 헤더 검사 |
| `tests/test_upload_limit_safety.py:21`, `:56`, `:83`, `:101`, `:144` | 신규 프로세스 invalid env, ZIP 경계/다중 엔트리, 수신 상한, 동시 2건 및 기본값 불변, 실패·취소 슬롯 반환 |
| `tests/test_autoparse_recovery.py:56`, `:87`, `:114`, `:126` | 양 에디션 기동 훅·실제 워커 저장, 중단 후 재시도, 오래된 순/500건/비활성, 지정 유형 보존 |
| `tests/test_perfection_hardening.py:64` | 공개 OCR 레이트리밋 검사 mock에 명시적인 `max_bytes` 인자 반영 |
| `tests/preassess_edition.test.cjs:80`, `:217`, `:240`, `:255` | 누락/null/문자열/0/201/1025/설정 실패, XHR·fetch 413, BUSY 재시도 |
| `docs/preassess_edition.md:9`, `:19`, `:23`, `:31` | 운영 범위, nginx 280m, 독립된 압축 해제 방어, 복구 상한과 공통 적용 |

### 검수 원문에서 반영하지 않은 제안과 조회 위험

- **목록·상세의 원본 로딩:** `app/main.py:10222`의 `list_documents`는 모든 `DocumentAsset` 컬럼을 조회하며 `:10204`의 크기 계산과 `has_file`에 원본을 사용한다. `app/routers/preassess_edition.py:299`의 `_documents`도 원본 전체를 조회하고 상세 응답 `:850`에서 존재 여부만 사용한다. 큰 원본을 여러 개 올리면 조회/폴링 중 메모리가 커질 수 있다. 요청대로 보고만 하며 수정하지 않았다. 현재 접근 코드를 둔 채 `defer`만 추가하면 해당 필드 접근 때 다시 원본을 읽게 된다.
- **multipart·외부 저장소 전환:** JSON/base64·DB 인라인 구조를 유지하라는 범위를 넘으므로 미반영했다. 동시 2건 제한은 수신/파싱/저장 경합을 줄이는 조치이며 단일 요청의 메모리 상한 측정이나 여러 워커 전체의 부하 보증은 아니다.
- **압축 해제 상한·엔트리·데드라인 자동 확대:** 압축폭탄/장시간 처리 방어를 약화시키므로 미반영했다. 현재 별도 환경변수와 기본 상한을 운영 메모에 명시했다. 200MB 단일 파일의 저장과 200MB 압축 해제 허용은 같은 계약이 아니다. ZIP은 두 엔트리 경계 및 25MB 원본 저장을 실제 HTTP로 확인한다.
- **일반판 화면의 동적 한도 연동:** 이번 요청이 지정한 프런트는 `/pre/`이므로 v4 화면은 수정하지 않았다. `app/static/v4/js/ent-apply-more.js:35`, `:311`, `:467`의 안내·선검사는 여전히 20MB다. 일반판 화면에서 20MB를 초과하는 업로드 안내/허용은 별도 작업이다.
- **줄바꿈 MIME base64 지원 확대:** 현재 프런트의 FileReader 전송 형식은 줄바꿈 없는 base64다. 입력 형식 변경은 이번 범위에서 제외하고, 기존 길이 검사와 디코드 뒤 실제 바이트 검사를 함께 유지했다.

검증 원문은 `data/preassess-validation/upload-limit-review/`에 보존한다. `focused.log`는 관련 Python 392개 통과, `node.log`는 실제 SPA DOM/전송 하네스 134개 통과 결과다. 실제 브라우저나 nginx를 구동한 검사는 아니다. 최종 HTTP 경계 및 전체 CI 결과는 아래에 기록한다.

추가한 실제 HTTP max+1바이트 검사까지 포함한 경계 테스트는 `2 passed, 353 deselected, 8 warnings in 47.16s`였다(`http-boundaries.log`). 첫 전체 CI는 파일 217 / 통과 216 / 실패 1, 정식 흐름 SRS 133 PASS / 0 FAIL이었다(`ci-8871-initial.log`, 종료 코드 `ci-8871-initial.exit`의 1). 실패 원인은 공개 OCR 레이트리밋 테스트의 mock이 새로 명시한 `max_bytes` 인자를 받지 못한 `TypeError`였다. 테스트 mock 한 줄을 호출 규약에 맞추고 해당 파일 4개 검사 통과를 확인했다(`hardening.log`). 실제 레이트리밋 동작이나 관련 제품 코드는 추가로 변경하지 않았다.

최종 전체 CI를 같은 명령으로 처음부터 다시 실행했다. 아래는 최종 출력의 마지막 결과 부분이며, 전체 원문은 `data/preassess-validation/upload-limit-review/ci-8871.log`에 있다.

```text
$ PYTHON=/Users/dany/glhac-wt-residual/.venv/bin/python bash tests/run_ci_local.sh 8871
──────── 파일 217 · 통과 217 · 실패 0 ────────
전 파일 통과 ✅
▶ 정식 흐름 서버(:8870) — e2e_srs_cycle
PASS 133 / FAIL 0
──────── 격리 실행 rc=0 · 정식 흐름 SRS rc=0 ────────
```

최종 종료 코드는 `ci-8871.exit`의 **0**이다. 업로드 경계·설정 fallback·기동 복구·수정된 레이트리밋 mock이 모두 이 최종 실행에 포함됐다. `git diff --check`도 통과했다. 변경 파일은 위 표에 있는 제품 코드·문서·테스트뿐이며 커밋하지 않았다.
