# 사전심사 원재료 정확도 변경·검증 기록

검증일: 2026-12-10. 작업 브랜치: `feat/preassess-materials`.
작업 시작 HEAD: `a83356bdd8b50f6662620eb417f25667b1aff22b`; 비교한 `origin/main`: `1c99df6d202a53a7f489dd17577be52f23bdec12`.

요청한 10개 결함을 공용 파서 보완과 사전심사 전용 표시로 나누어 반영했다. 원본 문서 필드·등록 원재료·기존 판정을 변경하지 않는 투영 계층에서 분류와 병합을 수행한다. 기존 suspect의 빈값·국가·회사·안내문도 담당자 화면에서 사유와 함께 보존한다. 새로 파싱하는 양식의 안내문은 원재료 후보 생성 전에 제외한다.

`app/main.py`는 수정하지 않았다. 다른 워크트리, 업로드 한도, 서버 기동부를 변경하지 않았으며 커밋·서버 실행·`run_ci_local.sh` 실행도 하지 않았다. AGENTS의 cli-v2를 먼저 호출했으나 Port 1에서 DNS 오류로 실패했다(`REJECT`, trace `c808f678`). 허용된 실패 fallback으로 구현했다.

## 변경 파일과 적용 범위

| 파일:줄 | 변경 | 적용 범위 |
|---|---|---|
| `app/state_machine.py:436` | 원재료 출처가 아닌 문서의 tail hit를 원재료 후보로 승격하지 않음 | 공용 |
| `app/screening.py:123`, `:202`, `:216`, `:702` | PDF 줄바꿈 부정문, 한국어 부정문, 부정 선언·원문 근거 반환 | 공용 |
| `app/intake.py:1340`, `:1530`, `:1578`, `:2384`, `:4202` | 부정 근거 보관, 안내행 제외, 기존 안내문 후보의 suspect 사유 | 공용 |
| `app/intake.py:1640`, `:1723`, `:1975` | 시트별 Form.3~10 경계, 제품·국영문 별칭·재료 행의 출처 | 공용 |
| `app/intake_write_service.py:27` | 재파싱 시 `_sheet_forms` 메타데이터 교체 | 공용 |
| `app/preassess_materials.py:41`, `:51`, `:84`, `:105`, `:131`, `:163` | 동의어 병합, 3그룹, 저위험 후보, 인증서 본문 연결, 위험 키워드·suspect 보존 | 사전심사 전용 |
| `app/routers/preassess_edition.py:406`, `:521`, `:584` | 초안·접수점검에 같은 정규화 사용; 비할랄 측정 경고 분리; 저위험 일괄 인증서 요청 해제 | 사전심사 전용 |
| `app/static/preassess/app.js:253`, `:378`, `:436`, `:481` | 그룹·별칭·근거·인증기관 표시, 폴더 경로 보존, 접힌 기타 측정값 | 사전심사 전용 |
| `app/static/preassess/style.css:7` | 원재료 영역 전체 폭, 긴 근거 줄바꿈, 모바일 배치 | 사전심사 전용 |
| `app/static/preassess/i18n.json:195`, `:410`, `:625` | KO/EN/ID 그룹·등급·사유·접수 안내 | 사전심사 전용 |
| `tests/test_preassess_material_accuracy.py:1` | 10개 결함 합성 픽스처 및 origin/main 대조 | 테스트 |
| `tests/test_preassess_edition.py:2160` | 정제수의 일괄 인증서 요청 해제에 맞춰 기존 메일 기대 수정 | 테스트 |
| `tests/preassess_edition.test.cjs:504` | 3개 언어의 그룹·인증기관·안전한 근거 렌더링·접힌 측정값, 업로드 경로 | 테스트 |
| `docs/preassess_edition.md:33`, `:285`; 이 문서 | 기존 다중 시트 미지원 설명 갱신, 검증 기록 | 문서 |

한국어 한 글자 별칭은 기존 `_contains_alias`의 단어 경계 규칙을 재사용한다. `개업연월일`에서는 `ing.dog`가 검출되지 않음을 회귀 검사했고, 저장돼 있던 오탐도 사업자등록증에서 재료 행으로 올라오지 않게 했다.

## 요구사항별 재현

픽스처는 실제 파일명과 필요한 짧은 문구로 합성했다. 고객 파일 자체는 테스트나 추적 파일에 추가하지 않았다.

| 번호 | 재현과 기대 결과 | 테스트 이름 접두사 |
|---|---|---|
| 1 | `사업자등록증.pdf`, `개업연월일`, 저장된 `Dog-derived material`; 신청자 문서·배치도·공정도에서 재료 승격 없음 | `test_01_` |
| 2 | 실제 Pork Free Statement의 `are not\ncontaining pork`, pork free/free from/does not contain/무돼지/돼지 유래 성분 없음/non-porcine; 부정 선언 근거 보존, 별도 함유 문장은 계속 탐지, 콜라겐은 확인 유지 | `test_02_` |
| 3 | 실린지·Lid Paper MSDS의 Blood/hemoglobin/kaldu/alcoholic beverage; 파일·문장과 함께 위험 키워드 섹션으로 이동. 본문이 잘린 기존 hit도 확인 대상으로 보존 | `test_03_` |
| 4 | Form 3-10의 번호 안내문·※ 주석 제외, `1,3-BG` 보존. 이미 저장된 안내문·국가·빈 suspect는 사유와 함께 유지 | `test_04_` |
| 5 | 제품/포장재/제조 관련 물질 경로에 따라 3그룹. EBS·칼슘 스테아레이트·Zn-St·아크라왁스와 에탄올 확인 유지 | `test_05_` |
| 6 | PE/TiO2/CaCO3/EBS/1,3-BG/PET/Ethanol 동의어 및 명시된 국영문 쌍 한 행. 모든 표기·출처·복수 용도·등록 판정 보존, BLOCK 우선. 일반 Alcohol을 Ethanol로 단정 병합하지 않음 | `test_06_` |
| 7 | 정제수·염·무기물·명확한 식물 추출물·안전한 합성물은 저위험 후보. 콜라겐·스테아레이트·글리세린·peptone·배양·알코올·불명 혼합물은 확인 필요 | `test_07_` |
| 8 | OLIGO-HA를 인증서 본문 제품표와 연결, 번호·BPJPH 표시. 파일명만의 일치나 신청서로는 연결 불가. 유효성 검토는 계속 필요 | `test_08_` |
| 9 | arsenic/cadmium/lead/mercury는 초안 경고·권고에서 제외, 접힌 기타 측정값. ethanol_pct는 경고 유지; 메인 `_quant_blockers` 불변 | `test_09_` |
| 10 | 한 파일의 Form.3 제품·별칭과 Form.5 재료를 함께 추출, Form.9 재고 항목은 새 재료로 올리지 않음. 단독 Form.5와 동일 재료 결과 | `test_10_` |

위험 키워드가 실제 성분임을 뜻하지 않으며, 부정 선언 역시 할랄 인증을 뜻하지 않는다. 인증서 연결 상태는 `validity=not_verified`로 보존하고 초안의 담당자 검토를 유지한다. 업체 접수 결과에는 판정·위험 근거를 노출하지 않는다.

## 실제 44개 파일 전후 재실행

입력: 요청한 `scratchpad/realtest/jil`의 실제 44개 파일. 변경 전은 작업 시작 HEAD의 격리 사본, 변경 후는 현재 코드로 실행했다. 같은 네이티브 텍스트를 사용하고 변경 후 XLSX는 실제 파일을 다시 파싱했다. 원본 파일·운영 DB는 수정하지 않았다.

**이 결과는 운영의 약 95행 전체 재실행이 아니다.** 이 환경에서 운영 호스트·LLM 연결이 불가능했고 기본 로컬 OCR 실행도 완료되지 않았다. 비교 실행은 OCR 미사용·LLM 비활성 조건으로 명시했다. 11개 파일은 텍스트를 얻지 못했고 CoA/MSDS 27개는 LLM 성분 추출이 없는 상태다. 따라서 아래 포장재·제조보조 0은 실제 재료가 없거나 안전하다는 의미가 아니다.

변경 전에는 그룹 기능이 없으므로 전후 비교용으로 출처 문서의 동일한 그룹 규칙을 적용했다.

| 그룹 | 변경 전 목록 행 | 변경 후 실제 재료 행 | 후: 저위험 | 후: 확인 필요 | 후: 인증서 연결 |
|---|---:|---:|---:|---:|---:|
| 제품 원재료 | 35 | 29 | 16 | 12 | 1 |
| 포장재 | 4 | 0 | 0 | 0 | 0 |
| 세정·윤활 등 제조보조 | 1 | 0 | 0 | 0 | 0 |
| 합계 | 40 | 29 | 16 | 12 | 1 |

변경 전 40행은 Form.5 재료 29개 + 안내문 4개 + 꼬리 위험 개념 7개였다. 변경 후 새 추출에서 안내문을 걸러내고 위험 개념은 별도 섹션으로 분리했다. 본문 재검색을 포함한 위험 키워드 표시 항목은 13건(재료 문서 11, 비재료 문서 2)이며 원문·파일·처리 사유를 보존한다.

- Form.5 원재료 이름 29개와 순서: 전후 동일.
- 제품 목록: 0 → 4개 (`질경이`, `질경이 프로`, `질경이 이너밸런스`, `질경이 2X 이너밸런스`), 국영문 8개 표기를 4개 제품 별칭으로 연결.
- `OLIGO-HA`: 확인 필요 → 인증서 연결. 본문 번호 `ID00410028587300925`, 발급기관 `BPJPH`. 파일명의 MUI보다 본문의 발급기관을 사용한다.
- 새 파싱의 suspect: 49 → 48. 안내행 전체 제외로 비이름 열에서 생긴 안내문 후보 1개가 새로 생성되지 않은 차이다. 기존 DB suspect를 삭제하는 처리는 없으며 저장된 안내문·빈값 보존을 별도 테스트했다.
- 44개 문서 첫 투영 약 2.17초, 같은 문서의 후속 접수 투영 약 0.014초(로컬 단일 측정).

원문 산출물은 Git에서 제외되는 `data/material-accuracy/`에만 보관했다:

- [전후 건수 JSON](../data/material-accuracy/real-file-comparison.json)
- [최종 로컬 실행 출력](../data/material-accuracy/native-final.log)
- [재실행 도구](../data/material-accuracy/replay_files.py)
- [변경 전 초안](../data/material-accuracy/native-before/draft.json), [변경 후 초안](../data/material-accuracy/native-after/draft.json)

운영 약 95행의 그룹별 최종 건수는 운영의 추출 필드·원문이 담긴 DB/JSON 스냅샷으로 추가 검증해야 한다. 현재 결과로 그 건수를 추정하거나 대체하지 않았다.

## 테스트 실행과 origin/main 영향 대조

`run_ci_local.sh` 없이 pytest 파일을 직접 실행했다. Python은 `/Users/dany/glhac-wt-residual/.venv/bin/python`, 환경은 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_RATE_LIMIT_PER_MIN=0`을 사용했다. 각 파일은 별도 pytest 프로세스로 실행했다.

| 검증 | 최종 결과 | 원문 |
|---|---|---|
| 전체 Python 201파일(기존 200 + 신규 1) | 재검증 포함 201/201파일, 합계 12,765개 통과 | [최종 파일별 결과](../data/material-accuracy/final-pytest-results.json), [첫 전체 실행 기록](../data/material-accuracy/all-pytest.log) |
| 인테이크·원재료·사전심사·패키지 자동채움·스크리닝 관련 24파일 | 합계 4,237개 통과 | [pytest 출력 원문 모음](../data/material-accuracy/related-pytest.log) |
| 최신 사전심사 + 신규 재현 | 기존 354 + 신규 60 = 414개 통과 | [최종 pytest 원문](../data/material-accuracy/final-edition-pytest.log) |
| origin/main 관련 23파일 | 23/23파일, 합계 4,132개 통과 | [origin 실행 기록](../data/material-accuracy/origin-pytest.log), [파일별 결과](../data/material-accuracy/origin-pytest/results.json) |
| 사전심사 Node | 81 통과, 0 실패 | [Node 원문](../data/material-accuracy/edition-node.log) |
| 관련 Node 5파일 | 151 통과, 기존 실패 3 | [Node 전체 원문](../data/material-accuracy/node-tests.log) |
| origin/main 감사자 UI Node | 25 통과, 동일 실패 3 | [origin Node 원문](../data/material-accuracy/origin-node-intake.log) |

초기 전체 pytest에는 2개 파일에서 실패가 있었다. 사전심사 메일의 3개 언어 테스트는 정제수에도 인증서를 요구하던 이전 기대값을 새 동작에 맞게 수정했다. 워크플로 모니터 1개 테스트는 다른 pytest 프로세스의 상대 DB 정리와 실행이 겹치면서 `no such table: case_application`이 발생했다. 테스트·앱을 수정하지 않고 모든 다른 pytest 종료 뒤 단독 실행해 4개 모두 통과했고, origin/main 단독 실행도 4개 모두 통과했다. 초기 로그를 덮어쓰지 않고 최종 근거 로그를 별도로 연결했다: [현재 워크플로 재검증](../data/material-accuracy/final-workflow-monitor.log), [origin 워크플로](../data/material-accuracy/origin-workflow-monitor.log).

최종 실행 명령:

```sh
PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_RATE_LIMIT_PER_MIN=0 \
  /Users/dany/glhac-wt-residual/.venv/bin/python -m pytest \
  tests/test_preassess_edition.py tests/test_preassess_material_accuracy.py -q

node --test tests/preassess_edition.test.cjs
node --test tests/preassess_edition.test.cjs tests/test_adm_intake_ui.cjs \
  tests/test_aud_intake_ui.cjs tests/test_package_recheck_ui.cjs tests/test_bulk_poll_window.cjs
```

관련 pytest 선정 파일은 `test_ai_r2_intake`, `test_ai_r2_screening`, `test_ai_r3_intake`, `test_ai_r3_materials`, `test_aud_intake_view`, `test_autofill_ownership`, `test_doc_intake_integrity`, `test_doc_write_service`, `test_factory_registration_autofill`, `test_form_tables_and_llm_failure`, `test_intake_cost`, `test_intake_cyrillic_probe`, `test_intake_deadline_scope`, `test_intake_pipeline_safety`, `test_intake_stream_logging`, `test_material_certificate_mentions`, `test_material_detail`, `test_package_autofill`, `test_parse_failures_screening`, `test_pending_material_guards`, `test_preassess_edition`, `test_preassess_loop`, `test_provider_parity`, 신규 `test_preassess_material_accuracy`다. 전체 파일별 실행 명령은 [검증 실행 도구](../data/material-accuracy/run_pytests.py), origin 선택 실행은 [origin 대조 도구](../data/material-accuracy/compare_origin.py)에 남겼다.

최종 pytest 출력 마지막 줄:

```text
414 passed, 8 warnings in 95.19s (0:01:35)
```

관련 Node 출력 요약 원문:

```text
ℹ tests 154
ℹ suites 0
ℹ pass 151
ℹ fail 3
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 412.341709
```

Node 실패는 `tests/test_aud_intake_ui.cjs:77`의 `applicant candidate panel exposes original selection and discussion only: ko/en/id`다. `intake.reviewer_notice`가 포함돼야 한다는 기존 assertion이며 origin/main에서도 같은 3개가 실패한다. 이 화면·테스트는 수정하지 않았다. Node 전체가 모두 통과했다고 보고하지 않는다.

공용 변경의 origin/main 대조는 신규 테스트 두 개에서도 직접 수행했다:

- Pork, Collagen, Ethanol, Water, Polyethylene, non-porcine gelatin, 부정/함유 혼합 문장 및 `개업연월일`의 기존 `screen_merged` 결과는 동일하다.
- 실제 Pork Free Statement의 줄바꿈 문장은 origin/main에서 Pork hit, 수정 후 부정 선언으로 처리된다.
- 저장된 사업자등록증 Dog hit는 origin/main에서 원재료 후보가 되지만 수정 후 승격되지 않는다.
- Form 안내문은 원문 재료 추출 경계에서 제외되며 정상 Form.5 원재료 텍스트는 동일하다.
- 저위험 분류·동의어 병합·3그룹·인증서 본문 연결·기타 측정값 강등은 사전심사 전용 투영이다. 공용 정량 판정과 등록 원재료 판정을 변경하지 않는다.

최종 `git diff --check` 통과. 변경된 메인 업로드·기동 파일 없음. 커밋 없음.
