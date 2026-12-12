# 사전심사 업체별 신청·보완 화면·담당자 보고서 메일

작업 기준: `feat/preassess-edition`, HEAD `34b13f9`, 2026-12-12. 커밋·새 의존성·DB 스키마 변경 없이 구현했다. cli-v2를 호출했으나 Port 1의 `api.openai.com` 연결 실패로 REJECT(trace `17c009e4`)되어, 제공된 AGENTS.md의 실패 시 fallback 규칙을 적용했다.

rev18 검수 보완 기준은 HEAD `83234de`다. 아래 계약은 검수 보완을 반영했다. 이번에도 cli-v2를 먼저 호출했으나 Port 1 DNS/연결 실패로 REJECT(trace `2076f52e`)되어 AGENTS.md의 fallback을 적용했다. 커밋·의존성 추가·전체 CI 실행은 하지 않았다.

## 기능별 변경

| 기능 | 변경 파일 | 검증 |
|---|---|---|
| 한 업체 한 진행 건·재심사·중복 경고/종료 | `app/routers/preassess_edition.py`, `app/preassess_cases.py` | 신규 Python 10개: 동시 생성, 같은 org의 다른 계정, 확정/보완/종료, 중복 링크·권한·비노출·증빙 보존, 오래된 번호 충돌, 같은 시각의 확정 차수 |
| 관리자 업체 목록 요약·표·검색·필터·정렬 | 위 서버 파일, `app/static/preassess/{app.js,core.js,style.css}` | 신규 Python 2개: 요약·org 격리·담당자 요청 개수·쿼리 수 고정. 실제 SPA Node 하네스에서 3개 언어 표·검색·정렬 검사 |
| 업체 현재 단계·확정 결과·PDF·항목별 보완·체크리스트 | 위 SPA 파일, `app/main.py`, `app/preassess_cases.py`, 전용판 라우터 | 신규 Python 9개: 항목별 유형 힌트·업로드 연결·멱등 재전송·상태·담당자 요청·만료 인증서·포장재 기원 증빙 3언어. Node에서 펼쳐진 항목과 분석 완료 후 버튼 활성화 검사 |
| `draft_outdated` 오표시 | `app/preassess_cases.py`, 전용판 라우터 | 신규 Python 7개: 검증·자동 반영·row_version·원재료·중복 표시·실제 근거 변경·이전 초안 회귀 |
| 담당자 HTML + PDF 메일·큐·재시도·재발송 | `app/preassess_reviewer_mail.py`, `app/mail_delivery.py`, 전용판 라우터, SPA | 신규 Python 18개: 가짜 SMTP MIME·3언어·PDF 바이트 일치·초안마다 1회·복구·3회 상한·권한·이스케이프·자동 접수·커밋 실패·담당자 변경·전용판 OFF |
| 3개 언어 | `app/static/preassess/i18n.json` | KO/EN/ID 키 일치·동적 문구·실제 SPA Node 검사 |

신규 서버 테스트는 `tests/test_preassess_workspace.py`에 46개다. 프런트 테스트는 `tests/preassess_edition.test.cjs`에 11개를 추가해 총 187개다. 기존 테스트의 활성 건 중복 생성 전제는 확정 후 재심사 또는 기존 이력용 공용 factory fixture로 조정했다. 접수 메일 커밋 장애 테스트는 담당자 메일의 별도 커밋과 구분해 기존 주장을 유지한다.

## 신청·권한·보존 계약

- `POST /pe/cases`: org 단위 DB 트랜잭션 잠금으로 조회와 생성을 직렬화한다. 진행 건이 있으면 HTTP 409 `ACTIVE_CASE_EXISTS`와 자기 업체의 기존 `case_id`를 반환한다.
- `supplement`는 보완 차수가 이어지는 진행 건이다. `ready`·`reject` 확정 또는 종료 후에는 새 건을 허용하며 이전 건을 목록에 보존한다. 이미 존재하는 여러 건을 자동 정리하지 않는다.
- `/pe/cases`의 담당자 응답에 `nib`, `applicant_accounts`, `recommendation`, `missing_required_count`, `applicant_action_count`, `priority_count`, `reviewer_report`, `updated_at`, `duplicate_cases`를 추가했다. 초안의 `list_summary`/접수 스냅샷과 일괄 조회를 사용한다. 목록에서 문서 원본·파서·LLM을 호출하지 않으며, 업체 수가 늘어도 조회 수가 증가하지 않는 테스트를 통과했다.
- 중복은 다른 org의 확정된 번호끼리, 또는 기존 서버가 남긴 `NIB_ALREADY_USED` 충돌의 제안 번호와 상대 건의 현재 번호를 비교한다. 상대 번호가 바뀐 오래된 충돌은 경고하지 않는다. 관리자와 배정 담당자만 상대 업체·건 링크와 경고를 받는다. 링크가 상세 접근 권한을 추가로 부여하지 않는다.
- `POST /pe/cases/{id}/close-duplicate`: 관리자 또는 해당 배정 담당자가 사유를 입력한다. `pe.closed_duplicate`에 사유·상대 건 ID를 남기고 기존 terminal 상태 `cancelled`로 종료한다. 업체에는 `closed`와 중립 안내만 보이며 내부 사유·상대 업체를 공개하지 않는다. 업로드·재제출·재분석은 기존 종료 가드로 차단한다.
- 종료 대상은 진행 건만이다. `ready`·`reject` 확정 및 종료 이력은 409로 차단하고 종료 버튼을 숨긴다. 종료된 상대 건은 중복 경고에서 제외한다. `can_open=false`인 상대 건은 링크 없이 표시하며, 접근 불가 딥링크의 오류가 폴링 초기화를 중단하지 않는다.
- `POST /pe/cases/{id}/reopen-duplicate`: 관리자만 사유를 입력해 종료 전 `from_status`로 복원한다. `pe.reopened_duplicate`에 사유·관리자·원래 종료 이벤트를 남긴다. 서류와 확정 결과는 유지한다. 새 건 생성과 같은 org 잠금으로 직렬화하고, 같은 업체에 다른 진행 건이 있으면 409 `ACTIVE_CASE_EXISTS`를 반환한다. 과거 오류로 종료된 확정 이력도 원래 결과로 복원할 수 있다.
- **업체 병합·서류 이동은 이번 범위 밖이다.** 어느 업체의 계정·원본·추출값·이력도 병합하거나 삭제하지 않는다. 번호 도용 가능성을 고려해 소유권 확인을 담당자가 수행한 뒤 중복 건만 종료한다.
- 메인 동작은 유지한다. `app/main.py`의 보완 힌트/연결 기록은 `edition.enabled()`일 때만 실행하며, `mail_delivery.send(..., attachments=())`는 기본값이 비어 있어 기존 호출과 동일하다. 기존 측정값·할랄 판정 생성 로직은 수정하지 않았다.

## 업체 보완과 최신성

상세의 `stage`는 서류 제출 → 분석 → 접수 점검 → 담당자 검토 → 결과 확정을 표현한다. 업체는 `pe.finalized`의 결과만 받으며 확정 전에는 PDF를 내려받을 수 없다. 다운로드가 시작된 뒤 다른 탭에서 재제출해도 허가받은 확정 스냅샷을 PDF 함수에 전달하므로 초안으로 바뀌지 않는다.

`supplement_items`는 공개 접수 actions와 담당자 `doc_request_items` 요청 이력을 합친다. 각 항목은 안정적인 `item_id`, `doc_type`, 업체용 설명, 연결 문서, 상태를 가진다. 항목 업로드는 기존 `/cases/{id}/documents`에 `supplement_item_id`와 유형 힌트를 보내며 서버가 해당 건의 활성 항목을 검증하고 실제 유형을 정한다. `pe.supplement_upload`에 연결을 기록한다. 항목별 파일 선택에서는 압축파일을 제외하고, 일반 묶음 업로드는 기존 흐름을 유지한다.

다른 항목에 명시적으로 연결된 문서는 `doc_type` 폴백 대상에서 제외한다. 항목 미지정 일반 업로드는 기존 유형별 연결을 유지한다. 요청 당시 문서 집합과 제출 완료한 요청 차수(`submitted_request_round`), 항목별 제출 문서(`supplement_submissions`)를 저장한다. 재제출 후 이전 요청은 비활성화되며 일반 업로드의 연결도 보존된다. 이후 차수 파일이 이미 제출한 항목 이력에 추가되지 않는다. 목록의 보완 건수도 같은 요청 차수 기준을 사용한다. 비활성 항목의 개별 업로드 버튼과 API 업로드는 닫힌다.

원재료 할랄 증빙과 인증서 갱신은 `halal_certificate`, 포장재 기원 확인은 기존 정본 유형 `origin_certificate`로 연결한다. 한국어·영어·인도네시아어 화면 모두 같은 항목 ID와 업로드 유형을 사용한다.

상태는 미제출/분석 중/제출됨/확인됨/다시 확인 필요다. 인식 완료만으로 담당자 확인을 자동 확정하지 않는다. 판독 실패·재작업·만료/무효 인증서·사업자번호 확인 필요는 다시 확인 필요로 표시한다. 최종 적합 결과가 나오면 보완 항목을 확인됨으로 표시한다. 체크리스트에는 활성 보완 항목의 유형과 건수를 반영한다.

다중 파일 항목은 모든 연결 파일을 검사한다. 하나라도 분석 중이면 분석 중, 분석 완료 후 하나라도 실패·만료·재작업 상태이면 다시 확인 필요다. 마지막 파일 하나가 정상이라는 이유로 제출됨으로 표시하지 않는다.

보완 제출 버튼은 업로드와 분석이 끝난 뒤 활성화된다. 제출 직후 분석이 다시 시작되는 경합은 기존 서버 `pe.submit_requested`의 자동 접수 복구 흐름이 처리한다.

기존 `upload_revision`과 `review_revision`을 따로 비교해 업체 화면은 대기 중인데 담당자는 확정할 수 없는 교착이 발생했다. 현재 `draft_outdated`, `review_outdated`, 확정 가드는 모두 `documents_changed`를 사용한다.

새 초안의 `applicant_document_revision`은 원본 문서 ID·파일 해시와 실제 내용이 바뀐 업체 재분석 이벤트의 버전/내용 해시를 비교한다. 내부 재처리·검증·자동 반영·원재료 스크리닝·중복 표시·파일명 정규화는 업체 변경에 포함하지 않는다. 재분석은 저장 직전의 원문·추출 필드와 비교하고 자동 반영의 메타데이터 변경 전에 지문을 기록한다. 내용이 같은 재분석은 버전을 바꾸지 않는다. 업체 재분석 API는 본인 업체에 한해 허용하고 큐에 요청자의 역할·ID를 전달한다. 담당자·시스템 재처리는 업체 버전을 바꾸지 않는다.

구버전 초안은 기존 업로드 지문(없으면 원본 생성 시각)과 이후의 업체 재분석 변경 이력으로 판단한다. 불안정한 `source_revision`/`review_revision`을 확정 차단에 다시 사용하지 않는다. 이미 확정된 초안의 재확정은 `ALREADY_FINALIZED`로 차단한다.

## 담당자 보고서 메일

- AI 초안 저장과 같은 트랜잭션에서 `pe.reviewer_report`의 `queued` 이벤트를 남긴다. HTTP 제출, 재제출, 분석 완료 후 자동 접수 모두 같은 경로다.
- 수신자는 현재 배정된 담당자 계정의 **`User.contact_email`**이다. 제출 시 기본 담당자는 기존 `GLHAC_PE_REVIEWER`다. 업체 이메일이나 문서에서 추출한 주소로 대체하지 않는다. 주소가 없으면 `skipped_no_email`과 경고 로그를 기록한다.
- 언어는 `GLHAC_PE_DEFAULT_LANG=ko|en|id`, 기관명은 `GLHAC_PE_ORG_NAME`, 화면 링크는 `GLHAC_PE_PUBLIC_URL`이다. URL에는 해당 건의 `?case=`를 붙인다. 미리보기의 `example.test` 주소는 예시 설정이다.
- HTML과 text/plain에 권고, 핵심 수치, 우선 확인, 업체 요청 서류, 원재료 그룹·주요 항목·제조사/공급사, 서류 상태·문제 문서, 위험 키워드·문맥 건수를 넣는다. 표는 기존 접수 메일의 인라인 CSS 구성요소를 사용한다. 목록은 15개로 제한하고 `외 N건`을 표시하며, 모든 값을 이스케이프하고 외부 이미지·스크립트를 넣지 않는다.
- 담당자 메일의 우선 확인은 파일·사유별로 중복 행을 병합한다. 소유권 확인/번호 중복을 사람이 읽는 문장으로 요약하고 필드명은 언어별 라벨 최대 5개와 `외 N개`로 표시한다. 표의 모든 셀은 320자 이내다. 구버전의 문자열 경고도 요약한다. 업체 접수 메일 렌더러는 변경하지 않았다.
- `build_report_pdf`를 다운로드와 첨부가 공유한다. 기존 보고서 본문/워터마크/문서번호를 유지하고 PDF trailer ID를 결정적으로 저장하여 같은 초안의 다운로드와 첨부 바이트가 같다. 첨부명은 `PE-YYYYMMDD-xxxxxxxx_{case_id}.pdf`다.
- 상태: `queued` → `sending` → `sent`/`failed`, 설정·수신자 부재 및 종료 시 `skipped_*`. 케이스 잠금, `notice_seq`, `delivery_id`, `attempt_id`, 120초 lease, `content_hash`로 동시/재진입을 제어한다. SMTP와 PDF 렌더링 중에는 케이스 쓰기 잠금을 놓는다. 발송 직전에도 담당자 변경·종료를 다시 검사한다.
- 기존 60초 리퍼에서 최근 7일의 보고서 이벤트를 회당 최대 20건 처리한다. 유실된 queued 작업은 30초 이후, 실패는 60초 이후, 중단된 sending은 lease 만료 후 재시도한다. 자동 시도 상한은 3회다. 결과 커밋 실패는 발송을 반복하지 않고 커밋만 최대 3회 재시도한다.
- 관리자/배정 담당자는 `POST /pe/cases/{id}/reviewer-report/resend`로 명시적 재발송을 요청할 수 있다. 살아 있는 sending lease는 409로 막는다. 명시적 재발송은 새 delivery ID로 시도 횟수를 초기화한다. 일반 재진입은 같은 초안을 두 번 보내지 않으며, **새 초안마다** 별도의 보고서를 보낸다.
- SMTP 수락 직후 프로세스가 완전히 중단되면 수신 서버의 트랜잭션과 로컬 이벤트를 원자적으로 묶을 수 없어 lease 복구 때 중복 수신 가능성은 남는다. 기존 SMTP 기반 접수 메일과 같은 한계이며, 정상 동시 호출·작업 재실행·커밋 재시도에서는 중복 방지를 검증했다.

## 검증과 남은 운영 확인

모든 실행은 `OLLAMA_URL=http://127.0.0.1:9`, 기존 `/Users/dany/glhac-wt-residual/.venv/bin/python`을 사용했다. 전체 CI는 실행하지 않았다.

- 전용판 기존 서버 359개, 접수 메일 29개: 388개 통과.
- 신규 서버 46개 통과. 마지막 기능 변경 뒤 관련 기존 확정·권한·시각·복구 테스트도 재검증했다.
- 메인 사전심사 루프/공용 메일 25개 통과.
- 기존 판정 계약 관련 6개 통과: 무삭제·미확정 측정값 처리·네이티브 판정 보존·업체 내부 노트 비노출. 중복 실행을 제외한 Python 합계는 **465개**다.
- 실제 SPA를 실행하는 Node DOM/전송 하네스 187개 통과. 새 표·보완 업로드·메일 상태·3언어를 포함한다.
- PDF 바이트 비교는 3개 언어에서 통과했다. 제공된 JIL·AMIRA 실서버 응답으로 PDF와 메일을 생성했고, PDF는 Poppler와 PyMuPDF PNG로 확인했다.
- 로컬 HTTP 서버는 sandbox의 포트 바인딩 제한(`Operation not permitted`), 브라우저 도구는 `The browser access host is unavailable`로 실행할 수 없었다. 실제 브라우저 레이아웃과 실제 SMTP 수신 확인은 운영 환경에서 남아 있다. 테스트는 가짜 SMTP이며 실제 메일을 발송하지 않았다.

로그는 `/private/tmp/pe-cases-focused.log`, `/private/tmp/pe-workspace-final.log`, `/private/tmp/pe-workspace-regression.log`, `/private/tmp/pe-shared-mail-regression.log`, `/private/tmp/pe-contract-invariants.log`, `/private/tmp/pe-case-node-final.log`에 있다. 정적 화면 fixture와 PDF 렌더는 `/private/tmp/pe-workspace-qa/`, 저장소 밖 미리보기 생성 스크립트는 `/private/tmp/render_pe_reviewer_preview.py`다.

요청한 HTML 미리보기:

- `/private/tmp/claude-501/-Users-dany-IdeaProjects-llmdev/b432c42e-490c-4cb7-9136-a44dcba242b9/scratchpad/pe/mail_preview/reviewer_jil.html`
- `/private/tmp/claude-501/-Users-dany-IdeaProjects-llmdev/b432c42e-490c-4cb7-9136-a44dcba242b9/scratchpad/pe/mail_preview/reviewer_amira.html`

## rev18 검수 보완 보고 — HEAD 83234de

검수 원문: `/private/tmp/claude-501/-Users-dany-IdeaProjects-llmdev/b432c42e-490c-4cb7-9136-a44dcba242b9/scratchpad/pe/rev18/gemini_rev18.txt`.

| 항목 | 원인·수정 | 수정 파일:줄 | 관련 검증 |
|---|---|---|---|
| 1. 중복 종료·복원 | 공용 terminal 검사만 하여 전용판 확정 결과를 무시했다. 진행 여부를 검사해 확정/이력을 409로 거절하고 버튼을 숨긴다. 관리자 사유·감사로 종료 전 상태를 복원하며 새 진행 건과 충돌하면 409다. | `app/routers/preassess_edition.py:1268`, `:1296`; `app/preassess_cases.py:39`; `app/main.py:53`; `app/static/preassess/app.js:313` | `tests/test_preassess_rev18.py:35`, `:48`, `:77`, `:91` — ready/reject, 문서·결과 보존, 권한·사유·감사, 생성/복원 동시성. 화면 테스트 `tests/preassess_edition.test.cjs:1392`, `:1401` |
| 2. 동일 유형 항목 혼입 | 유형 폴백이 다른 항목에 명시적으로 올린 문서까지 선택했다. 전체 명시적 연결 ID를 폴백에서 제외하고 일반 업로드의 유형 연결은 유지한다. | `app/preassess_cases.py:285`; `app/routers/preassess_edition.py:1322` | `tests/test_preassess_rev18.py:106`, `:123` — 동일 인증서/커스텀 유형 요청, 인증서 갱신과 원재료 증빙 분리, 일반 업로드 호환 |
| 3. 담당자 보완 재제출 | 새 초안에서 final이 없어지면 이전 요청도 active로 계산했고, 최신 초안 baseline으로 일반 업로드 연결을 잃었다. 요청 당시 문서 집합·제출 요청 차수·항목별 제출 문서를 보존하고 상세와 목록이 같은 차수를 사용한다. | `app/preassess_cases.py:150`, `:219`, `:240`; `app/routers/preassess_edition.py:1426`; `app/static/preassess/app.js:307` | `tests/test_preassess_rev18.py:161` — 접수점검 보완→재제출→담당자 검토→보완 요청→재제출→확정, 항목 지정/일반 업로드와 동일 시각 조합 4개; `:290` 구버전 이력; 화면 `tests/preassess_edition.test.cjs:1419` |
| 4. outdated 교착·재분석 누락 | 업체용 원본 지문과 담당자용 내부 분석 지문이 달랐다. 원본 집합·해시 및 실제 변경된 업체 재분석 버전을 단일 기준으로 사용한다. 내부 검증/자동 반영/재처리/중복 표시는 제외하고 내용 동일 재분석도 제외한다. | `app/preassess_cases.py:176`, `:185`, `:195`; `app/routers/preassess_edition.py:1190`, `:1532`; `app/main.py:8426`, `:8738` | `tests/test_preassess_rev18.py:205` — 업체/담당자/시스템, 변경/동일, 신/구 초안 12개; `:240` 큐의 요청자·권한; `:269` 과거 내용 해시 재사용; `:310` 자동 반영 제외; 기존 실제 업로드·내부 갱신 회귀 |
| 5. 경미 사항 3건 | 접근 불가 중복 링크·초기화 중단, 종료 상대 경고 잔존, 다중 파일의 마지막 파일만 검사하는 문제를 모두 반영했다. 보류한 경미 사항은 없다. | `app/static/preassess/app.js:313`, `:895`; `app/preassess_cases.py:78`, `:300` | `tests/test_preassess_rev18.py:48`, `:142`; `tests/preassess_edition.test.cjs:1434` |
| 6. 담당자 메일 | 내부 필드/사유 코드를 원문 그대로 출력했다. 파일·사유별 병합, 사람이 읽는 요약, 번역 라벨 5개+외 N개, 셀 320자 상한을 적용했다. 업체 메일은 변경하지 않았다. | `app/preassess_reviewer_mail.py:63`, `:86`, `:141`; `app/static/preassess/i18n.json` | `tests/test_preassess_rev18.py:336`, `:359` — 3언어, 30개 필드, 반복 사유, 길이·이스케이프·구버전 문자열; 기존 SMTP/PDF/업체 메일 회귀 |

관련 테스트만 실행했으며 중복 실행을 제외하면 **Python 207개, Node 197개 통과**다. 신규 rev18 서버 회귀는 34개다. 기존 전용판 서버 파일에서는 제출·확정·재제출·재분석·첨부 관련 73개만 선택하고 286개는 제외했다. 마지막 재분석 변경 후 rev18 및 공용 자동 분석 회귀 49개를 다시 통과했다. `git diff --check`도 통과했다. HEAD는 `83234de`로 유지되며 커밋과 새 의존성은 없다.

실행 로그:

- `/private/tmp/pe-rev18-regression.log` — 133개 통과(마지막 신규 자동 반영 회귀 추가 전).
- `/private/tmp/pe-rev18-edition-related.log` — 73개 통과, 286개 제외.
- `/private/tmp/pe-rev18-final-reprocess.log` — 49개 통과(신규 자동 반영 회귀 포함).
- `/private/tmp/pe-rev18-ui.log` — Node 197개 통과.

JIL/AMIRA의 제공된 admin 응답 스냅샷으로 요청한 `mail_preview/reviewer_jil.html`, `reviewer_amira.html`을 재생성했다. JIL 우선 확인은 16행, AMIRA는 28행이며 실제 표시 목록은 기존 15행 상한을 유지한다. 우선 확인 셀 최대 길이는 각각 91자와 97자다. JIL 소유권 문구는 “회사 정보 27개 항목 소유권 확인 필요 (회사명, 회사 주소, 대표자, 이메일, 전화번호 외 22개)”로 바뀌었다. 업체 HTML 미리보기들의 파일 해시가 그대로임을 확인했다.

브라우저 시각 검증은 Chrome 프로세스가 실행 환경에서 SIGABRT로 종료되어 완료하지 못했다(`/private/tmp/pe-rev18-render-mail.log`). 기존 PNG 미리보기는 재생성하지 않았다. HTML 내용·셀 길이·이스케이프와 실제 SPA DOM 동작은 검증했다. 실제 메일 발송은 수행하지 않았다.
