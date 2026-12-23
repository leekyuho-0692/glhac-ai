# 사전심사기 측정값 판정 근본안 검수

작성: 2026-12-11. 대상: `feat/preassess-edition`, 시작 HEAD `be3c996`.
작업 트리만 수정했으며 커밋·배포·전체 `run_ci_local.sh` 실행은 하지 않았다.

1~8절의 실행 수치는 근본안 최초 구현(`2e9b65a`) 기록이다. 해당 HEAD의 검수 지적을 반영한 변경과 최신 검증·골든 수치는 **9절 검수 1차 반영**에 기록한다.

## 1. 적용 범위와 검수 기준

설계 문서 `GLHAC_사전심사기_측정값판정_근본안_2026-12-11.md`와 rev8/rev9 검수 기록을 읽고 구현했다. 평문에서 표 구조를 추정하는 규칙이 삭제와 확정 판정까지 맡았던 문제를, 관측 보존과 확정 증거 검사로 분리했다. 기존 접수·분류·DB 모델·초안·저장 서비스 구조를 유지했다.

사용자 AGENTS 지시에 따라 cli-v2를 먼저 호출했다. Port 1에서 API 인증 오류(HTTP 401, trace `413d2d9e`)로 실패하여, 지시의 ‘cli-v2 실패 시 fallback’에 따라 직접 구현했다. 새 외부 의존성은 추가하지 않았다.

## 2. A: 판정 계약

| 불변식 | 구현 및 확인 |
|---|---|
| I1 무삭제 | 전용판의 `measurement_context.filter_fields`는 숫자와 관측 목록을 유지하고 문맥 사유를 붙인다. 저장 시 기존 AI 행을 합쳐 재판독하며, 근거 검사 실패·문맥 판단으로 행을 삭제하거나 숫자를 null로 바꾸지 않는다. 기존 수치·원문·`previous_verdict`를 보존한다. |
| I2 부적합 확정 | `app/measurement_evidence.py::strong_evidence(measurement, document)`가 모든 확정 판정의 공통 관문이다. 초안 reject는 차단 원재료 또는 strong인 할랄 측정값(`ethanol_pct`, `pork_dna`) fail에 한정한다. |
| I3 적합 확정 | pass에도 동일한 strong 검사를 적용한다. 단순 평문·출처 없는 기존 값·모호한 셀은 숫자가 기준 이하라도 review다. |

관측 상태는 `confirmed`, `needs_review`, `context_noted`이다. `needs_review`/`context_noted`에는 사유 코드, 사유 설명, 파일명, 원문 또는 원래 셀 값이 남는다. 원래부터 해석되지 않은 셀의 숫자 필드는 null일 수 있지만 `raw`와 `evidence`가 보존되며, 이미 추출된 숫자를 없애는 의미는 아니다.

할랄 항목의 review와 문맥 참고는 보완 근거에 표시한다. 할랄 외 측정은 기존 접힘 영역에 모든 관측을 표시하며 파일·사유·원문을 함께 제공한다. 내부 셀 격자는 신청자용 필드 응답에서 숨기고, 심사 근거에는 필요한 셀 문장만 표시한다.

### strong_evidence 정의

다음 조건을 모두 만족해야 한다.

1. 기존 `measurement_context._heading`/`_REPORT` 기준으로 제목 또는 파일명이 시험성적서를 나타낸다. 제조보고서와 SDS 문맥은 확정 근거로 인정하지 않는다. PDF 페이지 경계가 있으면 해당 표 페이지를 사용한다.
2. `_tables`에 저장된 PDF/xlsx/docx 셀 좌표를 다시 읽어 `raw`가 정확히 같고, 수치·부등호·LOD·범위가 같은 셀에서 재해석된다. 메타데이터의 `confirmed` 선언만 신뢰하지 않는다.
3. 해당 결과 셀, 결과 머리글의 괄호 단위 또는 같은 표 블록의 단위 열에서 단위가 하나로 확정된다. 돼지 DNA의 명시적 검출/불검출 단어는 셀 자체의 정성 단위 `detect`로 처리한다. 단위 없는 숫자 0/1은 확정하지 않는다.
4. 머리글 역할이 명시적인 result다. Sample/시료명/Lot/검체명은 sample_id이며 결과 열이 아니다. control, limit/spec, lod/loq, method 및 어느 셀이든 대조군으로 표시된 행은 확정하지 않는다. 병합·다단 머리글의 충돌, 열 폭 불일치, 다중 타깃 연결 불명확, 잘린 격자는 보수적으로 review다. 여러 머리글 블록은 각각의 행 범위를 사용한다. 돼지와 다른 축종을 함께 적은 셀의 검출 결과도 돼지 단독 결과로 확정하지 않는다.

구조가 없는 평문은 항상 strong=false다. 구조화 경로와 평문/기존 숫자가 다르면 양쪽을 유지하고 `conflicting_paths`로 review 처리한다. strong이어도 결과 자체가 불명확하면 `confirmed`로 승격하지 않는다.

## 3. B: 구조화 표 추출

| 입력 | 추출 및 저장 |
|---|---|
| PDF | 기존 PDF 접근 잠금과 페이지 제한 안에서 PyMuPDF 1.28 `page.find_tables()` 및 `extract()`를 사용한다. 셀 격자·외부 머리글·페이지·bbox를 보존한다. |
| xlsx | 기존 openpyxl 읽기 전용 워크북의 셀 값으로 시트별 격자를 보존한다. |
| docx | 기존 python-docx 표의 셀 텍스트를 보존하고 중복 XML 셀 좌표를 병합 모호성으로 기록한다. |

`_tables`는 `source`, `page`, `sheet`, `bbox`, `header`, `header_row`, `rows`, `ambiguous_cells`, `ambiguous_header`, `truncated`를 가진다. `_tables`, `_tables_truncated`, `_tables_error`는 `FIELD_POLICIES`에 등록했고, 문서 필드 갱신은 `write_document_fields`를 통한다.

문서당 최대 80개 표, 표당 400행·32열, 셀당 2,000자, 전체 20,000셀·200,000자(머리글 포함)로 제한한다. 제한에 걸린 표는 확정 근거가 되지 않는다. 기존 텍스트/OCR 경로와 잘림 경고도 유지한다. 표 추출 실패는 `_tables_error`로 남기고 평문 폴백을 계속한다.

열 역할은 한국어·영어·인도네시아어 머리글에서 판별한다. 2단 병렬 표에서는 다음 analyte 열을 경계로 하여 다른 블록의 단위를 빌리지 않는다. 원래 머리글을 새로운 규격/대조군 블록에 재사용하지 않도록 서로 다른 머리글이 한 격자 안에 나타나면 모호성으로 처리한다.

## 4. C: 메인과 전용판 분리

`GLHAC_EDITION` 미설정 시 구조화 추출·문맥 분류·시설약품 측정 연계·확정 증거 관문을 사용하지 않는다. `main._apply_document_measurements`의 메인 경로는 `1c99df6` 본문으로 복원했다. 전용판에서 추가됐던 단위/근거 메타데이터, 참조 기준 해석, 제조보고서 특수 판독, 인증서 월명 날짜·발급기관 보조 복구도 전용판으로 제한했다.

자동 대조는 Git의 신뢰된 `1c99df6:app/intake.py`를 별도 모듈로 읽어 같은 입력의 **값과 전체 측정 메타데이터**를 비교한다. 저장 대조는 해당 커밋의 저장 함수를 사용하여 문서 fields, DB 값·단위·verdict·note 및 재계산 verdict를 비교한다. 실자료는 코드로 실행하거나 임포트하지 않는다.

| 메인에 남긴 허용 수정 | 1c99df6 대조 사례와 결과 |
|---|---|
| ① 시험용액·시뮬란트 오독 | `Arsenic` 다음 `3 % Acetic acid`: 30000 ppm → 수치로 채택하지 않음. `Lead \| 10 % Ethanol simulant`: 100000 ppm → 수치로 채택하지 않음. 전용판에서는 해당 원문을 review로 남긴다. |
| ② 돼지 DNA 대조군 오독 | `Target / Result / Positive control`의 시료 Not detected와 대조군 Detected를 구분하여 시료 0으로 읽는다. 별도 Type 셀의 Positive control 행도 제외한다. 명시적 대조군 표가 아닌 입력은 기존 경로를 유지한다. |
| ③ 인증서 날짜 역할 | `Expiry Date: Issue Date: 2024-01-01`의 발급일을 만료일로 인정하지 않는다. BPJPH 만료일 없음 형식에서 AI가 제시한 발급일도 만료일로 인정하지 않는다. 거절된 날짜 후보는 `_field_meta`에 보존하며 다른 인증번호·발급기관 보충은 유지한다. |

나머지 2,160개 변형에서는 메인 추출값과 메타데이터가 1c99df6과 동일하다. 일반 수치, MSDS 수치, ND/상한/범위, 머리글 단위, 돼지 DNA 등 9개 저장 사례도 일치한다. `_quant_verdict` 전체와 전용판 분기를 뺀 `_apply_document_measurements`는 기준 커밋과 AST도 같다. 월명 만료일 복구 같은 비허용 확대는 OFF에서 기준 커밋과 동일함을 별도로 확인한다. BPJPH 관련 기존 가드는 유지하고 AI 반환 경계의 날짜 거절도 검사한다.

인증서 파서는 공급자 `none`의 규칙 경로와 AI가 빈 응답을 준 경로를 각각 기준 커밋과 대조한다. 메인에서 AI 누락을 자동 보충하지 않던 동작도 유지하며, 전용판에서만 보충한다. 규칙 파서 회귀 테스트에는 `rule_only_intake` fixture로 공급자를 명시했다. 기존 파서의 `llm_json`을 대체하는 테스트도 해당 경로(`provider=none`)를 명시하여 로컬 공급자 자동 감지에 영향을 받지 않도록 했다. AI 우선 경로는 별도 테스트에서 `openai`를 명시한다. 기존 기대 필드값은 그대로 검사한다.

## 5. D: 불변식 및 회귀 테스트

`tests/test_preassess_invariants.py`는 표준 라이브러리 `itertools`와 seed `20261211`의 `random`을 사용한다.

- 기본 변형: 3개 언어 × 5개 단위 위치/누락 × 4개 표 표현 × 3개 대조군 행 위치 × 3개 주석 × 4개 병렬 구성 = **2,160개**.
- 열 순서 섞기, 번호·축종 열, 선행/후행 파이프와 구분선, 인라인/좌우 단위 열/머리글 단위, 기준·LOD·방법 열, `불검출 (LOQ 5)`·`ND (<0.01)`·`-`, 다중 타깃과 병렬 표를 포함한다.
- 각 변형에서 원래 결과 셀 보존, 모든 추출 관측 보존, 비결과 셀 strong 금지, 실제 `_build_draft`의 reject 조건, 평문 strong 금지, 메인 기준 커밋 대조를 검사한다. 2,160개 반복에 **60초 미만** 시간 단언이 있다.
- 표준 CoA의 ethanol/pork fail은 각 6개 열 순열에서 strong 및 reject를 확인한다. 돼지 DNA 대조군·규격·LOD·방법 열은 별도 96개 순열로 확인한다.
- 생성 PDF/xlsx/docx의 실제 판독, 병합셀·변경 머리글, 셀 변조, 출처 없음, 경로 충돌, DB 기존 값·행 ID 보존, 재처리, 날짜 역할도 검사한다.

최종 실행 결과는 아래 검증 기록에 기재한다. 테스트 입력은 합성 데이터이며 업체 원문을 테스트 저장소에 넣지 않았다.

## 6. 골든 코퍼스 전후

제공된 `reproduce.py`로 변경 전 `be3c996`을 재현한 뒤, 동일 스크립트를 `/private/tmp/pe-root-reproduce.py`로 보완해 새 native 표 추출과 측정 상태 집계를 연결했다. 변경 전 DB는 `root-before.db`, 최종 DB는 `root-delivered.db`이며 결과 JSON과 로그는 `/private/tmp`에만 있다. 최종 보완 후 재실행에서도 아래 집계가 동일했다.

실자료 126개를 읽기 전용으로 판독했다. 저장된 운영 후보 이름과 OCR 텍스트를 사용하는 격리 재현이며 AI 호출·메일·서버 실행은 없다. 아미라 업체명은 제공된 운영 OCR/추출값을 재현 스크립트가 주입하므로, 이 비교를 새로운 OCR 정확도 평가로 해석하면 안 된다.

| 지표 | 질경이 변경 전 → 후 | 아미라 변경 전 → 후 |
|---|---|---|
| 회사명 | 주식회사질경이 → 동일 | 아미라 밀크 → 동일 |
| 문서 / 집계 대상 / 중복 | 44 / 39 / 5 → 동일 | 82 / 52 / 30 → 동일 |
| 원재료 행 / 고유 수 | 77 / 77 → 동일 | 20 / 20 → 동일 |
| 원재료 상태 | low_risk 17, needs_confirmation 60 → 동일 | low_risk 3, needs_confirmation 17 → 동일 |
| 제품 / 포장 / 가공보조 | 41 / 35 / 1 → 동일 | 18 / 0 / 2 → 동일 |
| 위험 키워드 목록 | 21 → 21 | 18 → 18 |
| 문맥 참고 목록 | 31 → 36 | 22 → 26 |
| 부정 선언 목록 | 3 → 3 | 1 → 1 |
| 만료 인증서 | 0 → 0 | 2 → 2 |
| actions | 5 → 5 | 2 → 2 |
| recommendation | supplement → supplement | supplement → supplement |
| 저장된 native 표 | 0 → 77 | 0 → 205 |
| 측정 관측 DB 행 | 8 → 49 | 3 → 21 |
| 숫자가 있는 관측 행 | 0 → 0 | 1 → 8 |
| 측정 verdict | review 8 → review 49 | pass 1·review 2 → review 21 |
| 새 상태 | 기존 상태 필드 없음 → needs_review 42·context_noted 7 | 기존 상태 필드 없음 → needs_review 10·context_noted 11 |

문맥 참고 목록은 원재료 문맥과 측정 문맥을 함께 표시하는 초안 목록의 수다. 측정 DB 행 수는 서로 다른 관측·출처를 보존한 수로, 고유 파라미터 수가 아니다. 두 코퍼스에서 최종 confirmed는 0이며, 원문이 불충분한 종전 pass도 review가 됐다. 질경이의 해석되지 않은 관측은 숫자를 임의로 만들지 않고 원문 셀/문장을 보존한다.

질경이 actions는 누락 서류 1건, 판독 실패 2건, 원재료 근거 2건이다. 아미라는 인증서 갱신 1개 action에 다음 2개 파일을 포함하고 원재료 근거 action 1개를 유지한다.

- `2 밀락골드_할랄인증서_20.07.26-28.09.26.pdf`
- `4 유산균_할랄인증서.pdf`

## 7. 남은 한계

- 이미지 PDF/OCR에 native 셀이 없으면 평문 근거만 남아 확정할 수 없다. OCR 텍스트를 표처럼 보이게 만들어 strong으로 승격하지 않는다.
- 다단·병합 머리글, 시트 내 서로 다른 표 배치, 다중 타깃 연결이 불명확하면 담당자 검토가 늘어난다. 병합 내용을 추정하여 다른 결과 셀에 적용하지 않는다.
- 보존 상한을 넘는 표는 잘림 표시와 기존 평문/꼬리 검사를 이용한다. 상한 밖 모든 셀의 구조 복원까지 보장하지는 않는다.
- 같은 문서의 서로 다른 관측은 보존되므로 검토 목록이 이전보다 길어진다. 이미 삭제되었고 재판독 입력에도 없는 과거 숫자는 복구할 수 없다.
- 코퍼스 재현은 저장된 OCR·후보를 사용한 회귀 검증이다. 운영 LLM 호출과 신규 OCR 품질, 실제 배포 동작은 이번 검증 범위에 포함하지 않았다.

## 8. 검증 기록

검증 환경은 기존 공유 venv의 Python 3.11, PyMuPDF 1.28.0, openpyxl 3.1.5, python-docx 1.2.0이다. 추가 패키지 설치는 없다.

- 불변식 파일: **26 passed, 31.11초**. 2,160개 반복의 60초 제한 단언 통과. 마지막 머리글 역할 변경도 포함한 결과다.
- 관련 16개 파일: **1,610 passed, 195.13초**.
- 추가 확장 19개 파일: **2,751 passed / 2 failed, 291.06초**. 시간 제한 테스트 2건은 독립 재실행에서 **2 passed, 2.26초**였다.
- 프런트엔드: `node --test tests/preassess_edition.test.cjs` — 173 passed.
- 전체 CI 스크립트는 실행하지 않았다.

최종 Python 묶음은 `GLHAC_LLM_PROVIDER=none`으로 로컬 공급자 자동 감지를 끄고 실행했다. 각 테스트가 별도로 대체한 AI 우선 경로는 그대로 검사한다. 자동 감지를 사용한 초기 실행의 실패는 수정 전 `be3c996`의 임시 Git archive에서도 대조했으며, 공급자 경로를 고정한 뒤 대부분 해소됐다. 테스트의 기대 결과를 약화하거나 skip/xfail로 숨기지 않았다.

확장 묶음에서 실패한 항목은 `tests/test_intake_pipeline_safety.py::test_archive_deadline_is_total_across_7z_calls[False/True]`이다. 0.55초 제한에서 `fake_7z.calls()`가 0이 되어 최소 2회 호출 기대에 못 미쳤다. 두 매개변수 모두 수정 전 `be3c996`에서도 같은 실패가 기록됐고, 해당 HEAD의 독립 재실행은 1 failed / 1 passed로 달라졌다. 현재 작업 트리의 독립 재실행은 코드 변경 없이 2 passed였다. 이번 작업은 7z/압축 해제 코드를 변경하지 않았다. 이 두 테스트의 시간 민감성은 남아 있으며, 확장 묶음 단일 실행이 전부 통과한 것으로 표시하지 않는다.

최종 관련 로그는 `/private/tmp/pe-root-stable-related.log`, 확장 로그는 `/private/tmp/pe-root-stable-extended.log`, 현재 7z 독립 재실행은 `/private/tmp/pe-root-archive-isolated.log`, 기준 HEAD 대조 로그는 `/private/tmp/pe-root-head-failures.log`와 `/private/tmp/pe-root-head-archive-stable.log`이다. 관련 묶음은 preassess 불변식·round2/3/fix1·material_accuracy·edition, coa_measurements, review_regressions, application_form_intake, material_certificate_mentions, ai_r3_intake, doc_write_service, doc_intake_integrity, cert_verify, autoparse_recovery, upload_limit_safety의 16개 파일이다.

재실행 명령의 공통 Python은 `/Users/dany/glhac-wt-bizparse/.venv/bin/python`이다. 핵심 합격 기준은 다음처럼 독립 실행할 수 있다.

```sh
GLHAC_LLM_PROVIDER=none /Users/dany/glhac-wt-bizparse/.venv/bin/python -m pytest -q tests/test_preassess_invariants.py
node --test tests/preassess_edition.test.cjs
```

## 9. 검수 1차 반영

대상은 `feat/preassess-edition`, 시작 HEAD `2e9b65a`다. 필독 원문 `/private/tmp/claude-501/-Users-dany-IdeaProjects-llmdev/b432c42e-490c-4cb7-9136-a44dcba242b9/scratchpad/pe/rev10/gemini_rev10.txt`의 Q2~Q4와 경미 의견을 반영했다. 기존 저장 서비스·DB 모델·분류 구조를 유지하고, 커밋·새 의존성·전체 CI 실행은 하지 않았다.

이번에도 cli-v2를 먼저 호출했지만 Port 1이 API 키 누락 HTTP 401로 REJECT했다(trace `26e7761a`). 사용자 AGENTS의 실패 시 fallback 조항에 따라 직접 수정했다.

### 항목별 원인·수정·테스트

| 항목 | 원인 | 수정 | 관련 검증 |
|---|---|---|---|
| Q1 무삭제 유지 | 다단 머리글의 역할을 보수적으로 바꾸면 분석항목 식별까지 잃거나, 메인 시뮬란트 마스킹이 전용판의 원문 검토 행도 없앨 수 있었다. | 모호한 블록에서도 항목·원문 셀 관측을 수집하고, 줄바꿈된 시뮬란트 원문은 전용판에서 review 관측으로 유지한다. 저장·재처리의 기존 행 병합 및 무삭제 구현은 유지했다. | 모든 생성 변형의 관측 보존, 기존 숫자·행 ID·수동 입력 보존, 재처리 테스트 및 `test_02a_pdf_simulant_does_not_become_30000_ppm`. |
| Q2-a 다단 머리글 | 바로 아래 행의 result만 검사해 control/limit/lod/method/sample/unit 하위 라벨을 놓쳤다. | 모든 역할 라벨로 하위 머리글을 탐지하고 하위 라벨을 우선한다. 상·하 역할 충돌, 미해석·누락·폭 불일치는 `ambiguous_header=True`로 확정 판정을 차단한다. | 비병합 상위 `Result (%)` 두 열과 16종 하위 라벨의 96개 순열. 하위 역할·모호성 직접 단언. |
| Q2-b 머리글 블록 | `header_index`에 method가 없고 첫 결과 머리글을 아래 블록에 재사용했다. | method를 포함하고 `_tables.header_blocks`에 블록별 시작·끝·머리글 범위를 기록한다. 분석항목 없는 후속 역할 행은 불확실한 블록으로 남긴다. 이전 저장 격자에 블록 정보가 없어도 다시 구분한다. | 3개 언어의 하단 방법 블록 18개 순열, 결과→방법→결과 블록 범위, 불완전 머리글 및 이전 저장 형식 검사. |
| Q2-c 대조군 행·식별자 | Sample/시료명이 result여서 대조군 행 검사를 건너뛰었다. | Sample/시료명/Lot/검체명은 sample_id로 분리한다. 명시적 결과 라벨만 result이며, 행의 어느 셀이든 대조군/control/NTC/PC/NC 등이 있으면 해당 행은 strong 불가다. | 4종 식별자 × 8종 대조군 × 6개 열 순열 = 192개. 숫자·DNA 및 비고 셀의 대조군도 별도 검증. |
| Q3-a 제조보고서 | `_form_or_photo`만 전용판 가드가 빠져 메인의 분류·명시 유형 파싱을 가로챘다. | `parse_report` 호출을 `GLHAC_EDITION == preassess`로 제한한다. | 규칙/AI 빈 응답 양쪽에서 제조보고서의 classify 및 3개 명시 doc_type 파싱 전체 응답을 `1c99df6`과 비교. |
| Q3-b 시뮬란트 | 첫 농도 토큰 때문에 같은 행 전체를 review로 치환했다. | 시험용액 농도 표현만 가리고 나머지 셀에 기존 추출 로직을 적용한다. 탭·복수 공백의 셀 경계를 넘지 않으며 `Ethanol: 2.5 % Ethanol` 같은 실제 결과는 보존한다. 메인은 시뮬란트만 있으면 새 review 행을 만들지 않는다. | Arsenic/Acetic acid/5 ppm→5.0, Lead/Ethanol/8 ppm→8.0, 줄바꿈 시뮬란트만 있으면 DB 행 없음. 마스킹한 입력의 기준 커밋 값·메타데이터 대조 및 저장·verdict 검사. |
| Q3-c DNA | 별도 대조군 파서가 즉시 반환해 다른 표의 양성을 누락하고 시료명·판정 열을 결과로 해석했다. | 별도 결과 반환 파서를 제거하고 명시적인 대조군 열·행만 가린 전체 텍스트를 기존 판독 루프로 처리한다. 새 표·문장에서는 이전 열 지도를 종료한다. 대조군을 가린 문서의 남은 양성에는 요청한 양성 우선을 적용한다. | 식별자/판정 열 유무 6종, 다른 표/문장의 양성을 앞·뒤에 배치한 경우 24종. 시료 0 및 별도 양성 1을 단언하고, 대조군 없는 문서는 기준 커밋과 동일한지 비교. |
| Q4 업체 노출 | 내부 판정·문맥 필드가 measurements_meta와 observations 안에 보존됐지만 최상위 키만 필터링했다. | 기준 커밋이 생성하던 메타데이터 키만 허용한다. observations의 value는 보존하고 새 내부 키는 제거한다. `_tables*`는 중첩 위치에서도 숨기며, 측정 목록 JSON note에도 같은 정책을 적용한다. 저장 내용·직원 응답은 유지한다. | `1c99df6`의 실제 측정 메타데이터에 내부 키를 주입한 뒤 업체 응답이 기준 응답과 정확히 같은지 검사. fields/extracted/history 중첩, 직원 응답, 원본 무변경, 측정 목록 API와 note 검사. |
| 경미 3건 | 미해석 결과 셀이 숫자보다 대표값 우선, 재파싱 시 표 상태 누락, PDF 페이지별 검사로 SDS 문맥 소실. | 대표값은 숫자 유무를 먼저 비교한다. `_tables_truncated`/`_tables_error`를 빈 표·표 없는 경우에도 전달한다. 이전 페이지 표제 문맥을 이후 페이지에 이어 적용하고 새 CoA 표제에서 전환한다. | 숫자 2.5와 미해석 `-`의 동시 보존, 표 상태 전달, SDS→9절→CoA→다음 페이지 네 페이지 판정. |

기존 2,160개에 위 Q2의 306개 변형을 더해 **2,466개**다. 모든 변형에서 I1~I3, 초안 reject 조건, 평문 strong 금지, 전용판 OFF의 값·전체 메타데이터 대조를 검사한다. 반복의 60초 제한은 유지했다. 나머지 테스트도 기존 기대값을 낮추거나 skip/xfail하지 않았다.

### 기준 커밋의 실제 결과와 요청 기대값의 차이

`1c99df6`을 별도 모듈로 실행한 결과, 요청 설명과 실제 동작이 다른 경계가 있었다. 이 두 경계에는 요청에 명시된 기대값을 적용했으며, 기준 커밋과 완전히 동일하다고 보고하지 않는다.

- 시뮬란트만 있는 `Arsenic\n3 % Acetic acid`는 기준 커밋에서 30000을 추출한다. 이번 결과는 메인 측정 행 없음이다. `Arsenic | 3 % Acetic acid | 5 ppm`의 기준 대표값도 30000이며 observations에 5가 있다. `Lead | 10 % Ethanol | 8 ppm`의 기준 결과는 lead 100000과 잘못 연결된 ethanol 0.0008이다. 이번에는 실제 결과 셀을 보존해 각각 arsenic 5와 lead 8로 읽고, 시뮬란트를 가린 입력을 기준 파서에 넣은 결과와 대조한다.
- 대조군을 가린 문서에 음성 및 양성 표가 공존하면 기준 `_pork_measurement`는 `pork_dna_unclear=True`를 반환한다. 요청의 기대값 1을 만족시키기 위해 **대조군 마스킹이 실제 발생한 문서에만** 남은 양성 우선을 적용했다. 대조군 없는 문서의 양성/음성 충돌은 기준 동작을 유지한다. 이 차이를 테스트에 명시했다.

### 최종 실행 기록 및 골든 재실행

동일한 126개 읽기 전용 원본과 저장 OCR·추출 후보를 사용했다. 격리 DB와 결과 JSON은 `/private/tmp/pe-round2`에만 저장했고 운영 DB·원본 파일은 수정하지 않았다. 최종 재실행은 `/private/tmp/pe-root-reproduce.py root-review1-final`이며, DB는 `root-review1-final.db`, 집계는 `root-review1-final-summary.json`, 전체 로그는 `/private/tmp/pe-review1-golden-final.log`다.

| 지표 | 질경이 `2e9b65a` → 검수 1차 | 아미라 `2e9b65a` → 검수 1차 |
|---|---|---|
| 회사명 | 주식회사질경이 → 동일 | 아미라 밀크 → 동일 |
| 문서 / 집계 대상 / 중복 | 44 / 39 / 5 → 동일 | 82 / 52 / 30 → 동일 |
| 원재료 행 / 고유 수 | 77 / 77 → 동일 | 20 / 20 → 동일 |
| 원재료 상태 | low_risk 17·needs_confirmation 60 → 동일 | low_risk 3·needs_confirmation 17 → 동일 |
| 제품 / 포장 / 가공보조 | 41 / 35 / 1 → 동일 | 18 / 0 / 2 → 동일 |
| 위험 키워드 / 문맥 참고 / 부정 선언 | 21 / 36 / 3 → 동일 | 18 / 26 / 1 → 동일 |
| 만료 인증서 / actions | 0 / 5 → 동일 | 2 / 2 → 동일 |
| recommendation | supplement → supplement | supplement → supplement |
| native 표 | 77 → 77 | 205 → 205 |
| 측정 DB 행 / 숫자가 있는 행 | 49 / 0 → 49 / 0 | 21 / 8 → 21 / 8 |
| verdict / confirmed | review 49 / 0 → 동일 | review 21 / 0 → 동일 |
| 관측 상태 | needs_review 42·context_noted 7 → 동일 | needs_review 10·context_noted 11 → 동일 |

검수 원문의 다단 머리글·하단 방법 블록·시료명 열 대조군은 코퍼스와 별도로 생성해 비결과 값의 strong 금지를 직접 단언했다. 골든에서는 측정 행 수와 모든 숫자가 유지됐으며, 업체·원재료·문서 중복·기존 보완 권고 집계도 유지됐다. 신규 OCR·운영 LLM 정확도는 이번 재실행의 평가 범위에 포함되지 않는다.

최종 관련 테스트 **12개 파일, 1,431 passed, 180.32초**다. 불변식 파일의 66개 테스트와 2,466개 변형의 60초 미만 단언을 포함한다. 로그는 `/private/tmp/pe-review1-related-final.log`다. 기존 공유 venv를 그대로 사용했고 추가 설치는 없으며, 표시된 8개 경고는 FastAPI/Starlette 및 PyMuPDF의 기존 deprecation 경고다. `git diff --check`도 통과했다.

```sh
GLHAC_LLM_PROVIDER=none /Users/dany/glhac-wt-bizparse/.venv/bin/python -m pytest -q \
  tests/test_preassess_invariants.py tests/test_preassess_round2.py \
  tests/test_preassess_round3.py tests/test_preassess_round3_fix1.py \
  tests/test_preassess_material_accuracy.py tests/test_preassess_edition.py \
  tests/test_coa_measurements.py tests/test_application_form_intake.py \
  tests/test_doc_write_service.py tests/test_doc_intake_integrity.py \
  tests/test_aud_intake_view.py tests/test_review_regressions.py

GLHAC_LLM_PROVIDER=none /Users/dany/glhac-wt-bizparse/.venv/bin/python \
  /private/tmp/pe-root-reproduce.py root-review1-final
```

최종 HEAD는 `2e9b65a`로 유지했다. 변경은 `app/intake.py`, `app/main.py`, `app/measurement_tables.py`, `app/measurement_evidence.py`, 불변식 테스트 및 이 보고서의 작업 트리 수정뿐이다. 전체 CI·프런트엔드 테스트·배포·커밋은 이번 반영에서 실행하지 않았다.

## 메인(glhac.co.kr) 병합 전 필수 작업 — 2026-12-11 기록

근본안 검수(Q3)에서 이 브랜치의 판독 개선 일부가 전용판 OFF(메인)에서도 동작해 측정값·인증서 경로가 1c99df6 과 달라지는 점이 확인됐다. pre.glhac.co.kr(전용판 ON)에는 영향이 없으므로 **pre 배포는 진행**하고, **main 병합·glhac.co.kr 배포 전에 아래를 전용판 한정 또는 메인 별도 검증으로 정리한다.**

- `_docx_parts` 문단·표 순서 변경(원래: 문단 전체 → 표 전체)
- `_xlsx_form_sheet`/`_form_or_photo`의 GLHAC 양식(Form.1~5) 처리: `[제품목록]`·제품명 줄 추가, 명시 유형(`coa_msds`/`halal_certificate`) 파싱 단락, Form 6~10 열 처리
- 원칙: 메인 본문·분류는 1c99df6 형식, 추가로 읽은 내용은 위험 검사에만 사용(엑셀 원문 시트와 같은 방식). 메인 대조 테스트로 확인.

## 실서버 2차 실행 잔여 결함 수정 — 2026-12-12

작업 기준은 `feat/preassess-edition`, `4884048`이다. 커밋·배포·새 의존성 설치 없이 작업 트리만 수정했다. 지정된 cli-v2를 먼저 호출했으나 설계 포트에서 `api.openai.com` DNS/연결 실패로 `REJECT`되었다(trace `5da3fb18`). 사용자 AGENTS.md의 실패 시 fallback 규칙으로 직접 수정했다. 읽기 전용 패키지를 코드로 실행하거나 import하지 않았고 저장소로 복사하지 않았다. 원문 렌더, OCR 캐시, 격리 DB, 재현 결과는 `/private/tmp/pe-round2/`에만 두었다.

### 결함별 원인과 변경

| 결함 | 원인·확인 근거 | 수정 위치와 결과 |
|---|---|---|
| 1. 묶음 MSDS의 시설약품이 제품 원료로 요청됨 | 167쪽 파일의 앞부분은 증빙 요약·사업자등록 등이다. 기존 판별은 앞 20줄/첫 구간에서 콜론이 있는 용도만 읽었고, 여러 SDS를 파일 단위의 한 용도로 취급했다. 실제 31쪽은 1절 용도 라벨과 값이 다른 열에 있고, 콜론 없이 살충 용도를 명시한다. 긴 Fipronil 화학명은 3절에서 줄바꿈 중간에 CAS/농도 열이 끼어 있다. | `app/preassess_sds.py:27,68`, `app/preassess_materials.py:52,502`, `app/intake.py:1960,2064`. 읽은 PDF 전체의 배치 순서 텍스트에서 각 GHS 1절의 제품명·용도와 그 3절 성분을 연결한다. 이번 원문에서 1절 13개를 확보했고, 문제 성분 6행 모두 product → processing_aid가 됐다. 용도 원문·구간 번호는 sources에 남는다. 개인위생·화장품·잔류농약 예외, 다른 SDS/성적서 구간 경계, 단일 파일의 기존 시설약품 라벨을 유지한다. 용도 구간을 못 찾으면 담당자 확인이며 업체 인증서 요청으로 보내지 않는다(`app/routers/preassess_edition.py:840`). |
| 2. PORK-ID 음성과 MSDS 문맥 제외가 위험 목록에도 남음 | `Probability` 마스킹 자체는 동작했다. 2차 결과에도 `probability_label`, `msds_safety_section` 근거가 이미 있었다. 그러나 72쪽 PORK-ID와 167쪽 MSDS 모두 `_truncated`가 있어, 표시 단계가 문서 전체를 근거 미확보로 취급하며 저장 hit를 다시 살렸다. Alcoholic beverage의 문장은 90쪽이라 저장된 40쪽 본문에도 없었다. MSDS 37·38쪽의 Probability/혈장 독성 문장, 90쪽의 alcoholic beverages 독성 분류를 원문에서 확인했다. | `app/preassess_context.py:21,87`, `app/intake.py:2066`, `app/preassess_materials.py:379,406,593`. OCR/LLM 앞부분과 별도로 읽은 native 텍스트의 문맥 scan을 보존한다. 같은 문서·같은 uid의 확인 가능한 hit만 이동한다. Pork-ID는 `negative_confirmed`와 `original_hit`·음성 근거를 보존하며 UI는 “음성 확인(근거)”를 표시한다(`app/static/preassess/i18n.json:282`). MSDS Pork/Blood plasma/Alcoholic beverage는 문맥 참고로 이동한다. 실제 조성 Ethanol/Glycerin 및 다른 문서·다른 양성 hit는 유지한다. 근거 없는 과거 tail hit는 계속 `evidence_unavailable`이다. |
| 3-a. 우유·식초 제조보고서 인식 | 우유는 native text가 없는 4쪽 스캔이고 `/Rotate=0`인데 내용이 옆으로 돌아가 있다. 식초는 1쪽 이미지 위에 메일 인쇄 머리글만 native text로 남아 있다. 두 문서 모두 원문 제목은 읽을 수 있다. 기존 OCR은 줄을 한 줄로 합쳐 제목 판별을 방해했고, 제목을 읽어도 성분 표가 없으면 성공한 AI `other`가 규칙 유형을 덮었다. | `app/intake.py:1962,2009,4095,4148`, `app/manufacturing_report.py:24`. 제조보고서 OCR의 줄과 페이지 경계를 유지하고, 제목/보고서 구조를 확인한 회전만 채택한다. 다음 스캔 쪽도 같은 회전으로 보고서 구조가 확인될 때만 채택한다. 제목 근거가 있으면 coa_msds로 분류하되 AI 성분 추출 fallback을 유지한다. 표 영역이 다음 페이지/용도·포장 설명까지 번지지 않게 했다. 우유 1·2쪽은 90도 보정으로 제목·원료표가 확인된다. 원료표의 세균수 등급을 OCR이 수치/기호로 잘못 읽은 후보는 원문과 함께 suspect로 남기고 업체 인증서 요청에 넣지 않는다. 원자료 저해상도/회전으로 남은 성분 판독 문제는 담당자 확인이다. |
| 3-b. HACCP 1차→2차 유형 변동 | 실제 2쪽 PDF에 native text와 “안전관리인증(HACCP) 적용인증서” 제목이 있다. 첫 제목이 추출 순서상 회사·주소·유효기간 뒤로 밀려 있다. 1차 저장 결과는 quality_cert, 2차는 other였다. `af7c61b..4884048`의 intake 변경 커밋 및 양 끝 15개를 동일 원문으로 대조한 결과, 전부 규칙 경로는 quality_cert, AI other 응답을 재현하면 other였다. 해당 범위에서 유형 선택 규칙의 결정론적 회귀는 확인되지 않았다. | `app/intake.py:4158`. 파일명 HACCP와 실제 인증서 제목이 함께 있을 때 구조 근거로 quality_cert를 유지한다. 신청서/체크리스트/파일명 단독은 인정하지 않는다. 필드·유효성 검토는 별도로 남는다. 당시 AI 원응답/추출 로그가 제공되지 않았으므로 실서버 발생 원인을 특정 커밋으로 단정하지 않는다. 확인한 취약 경로는 기존의 AI 유형 우선이며 이를 재현·차단했다. 커밋 대조 기록: `/private/tmp/pe-round2/haccp-history-1212.json`. |
| 3-c. 가공소금 파일 구분 | 요청의 `5 가공소금(수입신고필증 시험성적서).pdf`는 품목제조보고서가 아니다. 5쪽 묶음은 수입신고필증·수입신고확인증·도장·품질 시험성적·원산지증명서다. 별도 `5 가공소금(시험성적서 품목제조보고서).pdf` 3쪽 묶음에 제조보고서가 있고, 2차 결과의 대표본은 이미 coa_msds였다. 수입 묶음 5쪽 remarks의 **서로 다른 번호의 이전 원산지 인증서 취소**가 전체 파일을 무효/other로 만들었다. | `app/intake.py:2292,4174`. 같은 페이지의 현재 번호·remarks·취소된 다른 번호가 모두 확인된 경우에만 과거 인증서 참조로 구분한다. 현재 번호의 취소·상태 취소·번호 불명은 기존대로 유지한다. 수입 묶음은 본문 `Product Quality Inspection Report` 제목을 근거로 coa_msds, 담당자 검토로 인식한다. 인증서 유효성을 자동 승인하지 않는다. |
| 4. 합성 포장재 원료 기원 요청 과다 | 기존 저위험 목록은 짧은 PE/PET 등과 일부 정확한 별칭뿐이어서 IUPAC polymer 이름, Poly(…), 한글 중합체, C.I. Pigment 및 명확한 아조 안료 이름을 놓쳤다. | `app/preassess_materials.py:146,174,195`. 포장재에서 전체 화학명 문법을 일치시킨다. 동물성/유래 단서, amide, glycer, stear, fatty acid, tallow, oleate·sorbitan, 혼합물 및 기존 고위험 screening이 우선한다. 8행이 저위험으로 이동한다. EBS·Calcium/Zinc stearate는 유지하며, PEG sorbitan oleate·animal fat coated·불완전 상표/부분 일치도 확인 대상으로 남는다. |

일반 PDF의 기존 측정 추출 본문은 그대로 두고 새 OCR 줄 배치는 보조 문맥에 사용한다. 제조보고서/수입·시험 묶음에만 제목 판독용 줄 배치를 적용했다. 새 `_preassess_pdf_context`, `_sds_sections`, `_ocr_rotations`는 직원에게만 보이며 중첩 fields/history의 업체 응답에서도 숨긴다(`app/main.py:10383`).

### 재현 방법과 실서버 결과와의 차이

기존 `reproduce.py`를 바탕으로 `/private/tmp/pe-round2/replay-1212.py`를 만들었다. before는 `git archive 4884048`로 `/private/tmp/pe-round2/base-4884048`에 저장한 **코드만** 사용하고, after는 이 워크트리를 사용한다. 실자료는 원래 경로에서 읽는다. 저장된 실제 원재료 후보·공급사 정보·위험 hit를 재사용하며, 분류 결함은 저장 결과의 other 응답을 고정한 AI stub으로 재현한다. 새 모델 호출·서버·알림·메일은 없다. 해당 PDF는 실제 `parse_file` 경로를 거치며, OCR 서비스 대신 이미 설치된 로컬 Tesseract와 캐시를 사용한다. 다른 문서는 기존 로컬 텍스트 캐시를 사용한다.

따라서 아래는 **동일한 로컬 재현 조건의 4884048 → 수정본 대조**이며 운영 재실행 수치로 표현하지 않는다. 운영 OCR/AI 원응답은 없으므로 로컬 재현과 저장된 실서버 결과는 완전히 같지 않다. 특히 질경이 사진 2건은 로컬 OCR 캐시에 글자가 없어 재업로드 actions가 두 버전 모두에 있고, 에탄올 용도 필드도 재현에 없어 제품 41/가공보조 0이다. 운영은 제품 40/가공보조 1이다. 아미라 일부 제조보고서 OCR 및 원문 전체의 위험 hit 수도 다르다. 회사 정보·사업자번호 충돌은 이번 재현/수정 범위가 아니다.

| 지표 | 질경이 로컬 before → after | 아미라 로컬 before → after |
|---|---|---|
| 문서 / 중복 | 44 / 5 → 동일 | 82 / 30 → 동일 |
| 원재료 행 / 고유 이름 | 79 / 75 → 동일 | 27 / 27 → 동일 |
| 제품 / 포장 / 가공보조 | 41 / 38 / 0 → 동일 | 20 / 0 / 7 → **14 / 0 / 13** |
| low_risk / needs_confirmation | 18 / 61 → **26 / 53** | 4 / 23 → 동일 |
| 포장재 확인 행 / 업체 요청 고유 이름 | 24 / 23 → **16 / 15** | 0 → 0 |
| 위험 / 문맥 참고 / 음성 선언 | 20 / 36 / 3 → 동일 | 19 / 10 / 1 → **15 / 14 / 1** |
| suspect 후보 | 47 → 47 | 94 → 95 (불완전 우유 OCR 후보를 직원 확인으로 보존) |
| 인식 / 미인식 / 중복 | 36 / 0 / 5 → 동일 (추가로 unreadable 2·attached 1) | 46 / 6 / 30 → **50 / 2 / 30** |
| 업체 actions 수 | 5 → 5 | 2 → 2 |
| 업체 actions 내용 | 공장등록증·사진 2건·제품 원료 요청은 유지; 포장재 요청 이름 **8개 감소** | 만료 인증서 갱신 2건 유지; 제품 원료 할랄인증서 요청에서 **시설약품 6개 제외** |
| recommendation | supplement → supplement | supplement → supplement |
| 측정 DB 행 / verdict | 32 / 전부 review → 동일 | 6 / 전부 review → **8 / 전부 review** |
| 기존 측정 행·값 손실 | **0** | **0** (인식된 수입/시험 묶음의 납 미판독 None 행 2개 추가, 사본별 보존) |

참고로 저장된 **2차 실서버**는 질경이 79행, 18 low_risk/61 확인, 제품·포장·가공보조 40/38/1, 위험·참고·음성 18/40/3이다. 아미라는 27행, 4 low_risk/23 확인, 20/0/7, 14/11/1이며 인식 47·미인식 5·중복 30이다. 이 운영 수치와 위 로컬 전후 수치를 혼합하지 않았다.

아미라 지정 4개 파일은 모두 수정 후 인식된다(우유·식초·수입/시험 묶음은 coa_msds, HACCP는 quality_cert). 다른 가공소금 제조보고서 묶음도 coa_msds를 유지한다. 로컬 재현에 남은 미인식 2건은 교육수료증과 게피르 보고서다. 게피르 보고서는 운영 대표본이 product_list였지만 로컬 OCR/stub에서는 사본 other가 남는 차이로, 이번 수정으로 새로 생긴 미인식이 아니다. 수치가 불명확한 우유 성분은 자동 확정하거나 업체 요청에 추가하지 않았다.

추가 검증기 `/private/tmp/pe-round2/validate-1212.py`가 두 DB의 문서 해시와 실제 읽은 **126개 문서**를 대조했다. 기존 원재료 이름과 `(document_id, param_key, value)`가 모두 after에 남고, 시설약품 6개/포장재 8개가 업체 actions에서 빠졌으며, 해당 위험 4건의 이동과 지정 문서 인식을 단언한다. 결과는 `1212-validation.json`과 `1212-validation.log`에 있다.

### 테스트와 메인 OFF 대조

신규 합성 회귀는 `tests/test_preassess_live_round2.py` **68개**다. SDS 혼합·동일 성분의 복수 용도·줄바꿈/CAS 열·개인위생·잔류농약·성적서 경계, 같은 uid의 다른 문서/양성/불명 결과, 근거 없는 tail, 포장재 전체 일치·동물성 단서 우선, 원문 제목·회전·페이지 경계·불완전 OCR, 직원 전용 메타데이터를 검사한다.

전용판 OFF에서는 `10b43a8:app/intake.py`를 별도 모듈로 불러 규칙/AI 경로의 전체 분류 응답, 측정값과 전체 메타데이터, PDF 본문/파싱 필드, 취소 인증서 처리를 대조한다(`tests/test_preassess_live_round2.py:278`). 대조 대상의 동작 차이는 **0**이다. 공용 `main.py` 변경은 새 전용판 내부 메타데이터 3개를 업체에게 숨기는 것뿐이며 기존 측정값은 그대로 노출된다. 기존 문서에 이 새 키가 없으면 응답 변화가 없다.

- 관련 Python **7개 파일, 984 passed, 152.13초**: `/private/tmp/pe-round2/1212-final-related-tests.log`.
- 마지막 문맥 경계 보강 후 변경 영향이 있는 핵심 **6개 파일, 628 passed, 30.45초**를 재검증: `/private/tmp/pe-round2/1212-final-core-tests.log`. `tests/test_preassess_invariants.py` 전체와 기존 2,466개 변형/I1·자동확정 금지 검사를 포함한다.
- 전용판 프런트엔드 **176 passed**: `/private/tmp/pe-round2/1212-frontend-tests.log`. 새 표시 상태는 기존 범용 렌더러와 3개 언어 사전으로 처리한다.
- `git diff --check` 통과. 전체 CI는 실행하지 않았다. 기존 공유 venv와 기존 PyMuPDF/Tesseract만 사용했다.

```bash
GLHAC_LLM_PROVIDER=none /Users/dany/glhac-wt-bizparse/.venv/bin/python -m pytest -q \
  tests/test_preassess_live_round2.py tests/test_preassess_invariants.py \
  tests/test_preassess_round2.py tests/test_preassess_round3.py \
  tests/test_preassess_round3_fix1.py tests/test_preassess_material_accuracy.py \
  tests/test_preassess_edition.py
node --test tests/preassess_edition.test.cjs
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/replay-1212.py 1212-before
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/replay-1212.py 1212-after
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/validate-1212.py
```

읽기 제한/자동확정 계약은 유지한다. 40쪽 OCR/LLM 및 20만 자 상한을 늘리지 않고, 상한 이후 이미 읽는 native text를 보조 근거로 사용한다. 텍스트가 없는 상한 이후 이미지나 문맥 수집 상한 때문에 근거를 확보하지 못한 신호는 담당자 확인으로 남는다. 새 문맥 메타데이터와 회전 보정은 **재파싱 시 생성**되므로 운영의 기존 분석 결과에 반영하려면 배포 후 해당 문서 재처리가 필요하다. 이번 작업은 운영 배포나 재처리를 실행하지 않았다.

## Q3 메인 판독 격리 — 2026-12-23

대상 `feat/halal-material-tiers`, 시작 HEAD `d3eabfe`, OFF 기준 `1c99df6`.
커밋·push·stash·배포 없이 작업했다. cli-v2는 설계 포트의 DNS 연결 실패로 REJECT(trace `e4e3bd6e`)되어, 사용자 AGENTS의 실패 시 fallback을 적용했다.

`app/intake.py`의 공용 함수에 전용판 조건을 추가했다. OFF는 DOCX의 문단 전체→표 전체 순서, 기존 XLSX 원재료표 본문/행 해석, 기존 분류와 명시 유형 추출, 인증서 만료일 추출·누락 메타를 유지한다. Form.1·2 구조 추출, Form.3~10 시트 해석, 제품명/원문 시트 추가, 새 사업자등록증 제목 보강, 재파싱의 저장 OCR 메타 주입은 ON에서만 적용한다. 추가 엑셀 셀은 OFF 본문에 넣지 않고 위험 검사에만 전달한다. 새 `application_form` 어휘도 OFF 분류 프롬프트/응답 허용 목록에서 제외했다.

Q3-b 시뮬란트, Q3-c DNA 대조군, 제조보고서 회전 OCR·메일 머리글 재OCR, HACCP 제목, 과거 인증서 취소 참조, SDS 문맥/표 증거 처리는 HEAD에 이미 가드가 있어 그대로 유지했다. OFF에서 새 모듈이 호출되면 실패하도록 하는 회귀도 추가했다. `screening.py`, `material_tiers.py`, `cert_verify.py`, `preassess_materials.py`의 판정 규칙은 수정하지 않았다.

| 비교 | 문서 수 | 본문·분류·추출 필드·측정/메타 차이 | 필터 없는 전체 JSON 차이 |
|---|---:|---:|---:|
| OFF 수정 전 HEAD vs 기준 | 105 | 95건 / 800필드 | 96건 / 847필드 |
| OFF 후보 vs 기준 | 105 | **0건 / 0필드** | **9건 / 49필드** — 위험 검사만 |
| ON 후보 vs HEAD | 105 | **0건 / 0필드** | **0건 / 0필드** |

지정 실자료의 모든 PDF/PNG 69건, 합성 서류 34건, 저장소 fixture 2건을 각각 별도 프로세스·임시 SQLite로 실행했다. `parse_file → classify → parse_typed_text` 및 3개 명시 유형과 직접 측정 추출 결과를 저장했다. AI는 비활성화하고 사진/스캔에는 동일한 로컬 Tesseract 어댑터·이미지별 캐시를 사용했다. 회전 스캔 2건은 ON에서 모두 90도 보정·coa_msds, OFF에서는 기준과 같은 본문·other를 확인했다. 실제 운영 OCR/모델 응답을 재현했다고 주장하지 않는다.

OFF 전체 JSON의 남은 9건은 `_tail_screening`에만 있다. 7건은 별도 이식된 screening의 키워드·부정 선언·Probability 문맥 처리이며, 2건은 허용된 엑셀 추가 셀 위험 검사다. 해당 키만 제외한 판독 차이는 0이고, 원본 차이 JSON에는 9건을 모두 남겼다. 파일별 원인·유지 이유는 아래 보고서의 표에 기록했다.

합성 회귀 `tests/test_main_isolation_q3.py`는 기준 코드에서 고정한 전체 응답 section 스냅샷과 호출 경계 검사를 포함하며, 실서류·scratch·git history에 의존하지 않는다. 최종 일반 conftest 실행은 **42 passed**다. Form.1·2 기존 모듈은 OFF에서 9건이 새 격리 요구와 충돌하지만 ON을 명시하면 **89 passed**다. 기존 테스트는 수정 허용 범위 밖이라 변경하지 않았다.

기존 Python `tests/` 전체는 **21,295 passed / 169 failed**(21,464건, 1,723.17초)다. 이 중 **128건은 원본 HEAD에도 같은 실패**(전역 로그 비활성화에 따른 caplog 단언 125건, Paddle OCR 환경 3건), **41건은 기존 OFF 테스트 기대값과 이번 기준 동일성 요구의 충돌**이다. 기존 전체 수집 이후 추가한 Q3 최종 42건과 마지막 저장 메타 가드에 영향 있는 기존 ON 2건은 별도로 모두 통과했다. Node는 **728 passed / 9 failed**이며 원본 HEAD에서도 같은 9건이 실패한다. 기존 테스트 수정은 허용 범위 밖이므로 그대로 두었다. 전체 실패 0 조건은 미충족이며 실패 목록·원본 대조·원인별 수치는 아래 보고서에 남겼다.

전체 보고서·재현 도구·원본 대조 JSON·테스트 로그: `/private/tmp/claude-501/s/884919035641/scratchpad/q3/` (`report.md`, `compare.py`, `manifest.json`, `off-diff.json`, `on-diff.json`, `q3-final.log`, `pytest.log`, `node.log`).
