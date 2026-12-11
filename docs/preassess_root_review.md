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
