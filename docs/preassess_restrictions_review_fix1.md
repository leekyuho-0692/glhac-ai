# 사전심사 제한 검수 수정 보고서 — 2차 최종 방향 반영

작업 폴더: `/Users/dany/glhac-wt-material-tiers`. 커밋·브랜치 변경·stash 없이 기존 작업 트리 변경 위에 수정했다. 사전심사 제한은 **돼지·알코올만**, 판정은 **AI 보완 제안이며 담당자가 최종 결정**하는 정책을 유지한다. 비에탄올 허용은 자동 할랄 인증이나 증빙 면제가 아니다.

## 2차 수정 내용과 위치

| 지적 | 수정 파일:줄 | 반영 내용 |
|---|---|---|
| 상: 미등록 수식어·공백 괄호 우회 | [screening.py:272](../app/screening.py#L272), [screening.py:339](../app/screening.py#L339), [preassess_quick_check.py:200](../app/preassess_quick_check.py#L200) | 임의 `modifier`를 허용하던 `_MODIFIED_ALCOHOL` / `_ETHANOL_MODIFIER` 분기를 제거했다. 명시된 비에탄올 화학명만 마스킹한다. 빠른 확인의 `chemical_suffix`는 허용 이름 전체 일치와 단일 알코올 하위 성분을 모두 요구한다. `소스 (알코올)`·`Sauce (Alcohol)`·`Novelmodifier (Alcohol)`는 보완 제안이다. 허용 이름을 포함한 다른 혼합물도 전체 일치가 아니면 재귀 분해한다. |
| 상: 한국어 복합 수식어·후행 복합어 | [screening.py:321](../app/screening.py#L321), [screening.py:372](../app/screening.py#L372) | 화이트리스트 마스킹 뒤 남은 `에탄올/알코올/알콜`은 접두·접미·숫자 경계로 제외하지 않는다. 수식어를 하나씩 열거·반복하는 블랙리스트 자체가 필요 없어져 `곡물발효알코올`, `무수변성에탄올`, `알코올함유`, `변성알코올40호`를 모두 탐지한다. `벤질 알코올2%`의 `%` 제거 정규화에서도 허용 이름은 유지한다. |
| 추가로 확인된 문서 수집 경로 | [intake.py:1335](../app/intake.py#L1335) | 별도 `_NON_ETHANOL_ALCOHOL` 정규식을 없애고 스크리너의 화이트리스트를 공유한다. 기존 코드에 명시된 `fatty alcohol(s)`도 공통 허용 목록에 유지한다. 문서 원문·원료 목록·빠른 확인이 같은 기준을 사용한다. |
| 중: 사케 복합어 | [screening.py:96](../app/screening.py#L96) | 한국어 위험 어간에 `사케`를 추가했다. 기존 온톨로지 별칭과 일치하며 `사케향`, `사케추출물`을 탐지한다. |
| 중: 메일 근거·None | [preassess_reviewer_mail.py:156](../app/preassess_reviewer_mail.py#L156), [preassess_reviewer_mail.py:185](../app/preassess_reviewer_mail.py#L185), [preassess_reviewer_mail.py:189](../app/preassess_reviewer_mail.py#L189) | 메일의 HTML·일반 텍스트에 위험 키워드, 파일명, 문맥 상태, 근거 문장 표를 추가했다. PDF와 같은 `risk_keywords`를 사용한다. `preassessment_verdict=None`은 `—`로 표시한다. 과거 문자열형 키워드, 근거 문자열/목록/None, HTML 이스케이프를 보존한다. 기존 표의 행·셀 길이 상한과 생략 안내를 따른다. |
| 중: 부가 문맥의 Benzil/Setil Alkohol | [screening.py:414](../app/screening.py#L414) | `alkohol` 일반 주류 별칭의 화학명 마스킹은 `kma_name_only=False`에서도 적용한다. KMA 이름 단독 면제와 분리했으며 `Benzyl Alcohol`의 부가 문맥 `mushbooh` 증빙 요구는 유지한다. 별도 `Alkohol`, 돼지 성분, 직접 등록된 온톨로지 정체성은 남는다. |
| 하: 반복 온톨로지 조회 | [material_tiers.py:5](../app/material_tiers.py#L5), [preassess_edition.py:631](../app/routers/preassess_edition.py#L631), [preassess_edition.py:709](../app/routers/preassess_edition.py#L709), [preassess_edition.py:722](../app/routers/preassess_edition.py#L722) | 케이스 초안마다 온톨로지를 한 번 읽고 UID/E번호 색인을 만든다. 등록 원료·원료명 후보·본문 키워드 제한 조회에 같은 색인을 전달한다. SQL 이벤트로 E번호 원료 3개와 본문 키워드가 있어도 해당 SELECT가 1회임을 검증했다. |
| 하: 근거 추출 지연 계산 | [screening.py:233](../app/screening.py#L233) | 문장에 일치하는 일반 알코올 별칭을 만났을 때만 `ethanol_aliases=True` 키를 만든다. `wine`은 일반 키 1회, `Alkohol`은 일반·마스킹 키 각 1회, `ing.ethanol`은 마스킹 키 1회이다. |

## 허용 목록의 출처

- 요청에 명시된 12계열의 영문·인니어·한국어 이름을 반영했다. `phenethyl / phenyl ethyl / fenil etil / fenetil / 페네틸`을 모두 포함한다.
- 추가 이름 22개는 기존 [Kepkaban 301 데이터](../app/data/kepkaban301.json)의 **section f** `name_id/name_en`에서 가져왔다. 등록 번호는 코드 주석에 남겼다: 241, 450, 502, 1083, 1180, 1226, 1234, 1235, 1244, 1249, 1474, 1497, 1505, 1509, 1510, 1535, 2611, 2695, 2937(두 이름), 3417, 3427. 예: `Patchouli Alcohol`, `Cinnamyl Alcohol`, `Arachidyl Alcohol`, `Normal Buthyl Alcohol`(원문 철자 유지).
- 등록명이 `… Alcohol`로 끝나면 그 **등록된 접두사만** 괄호형에도 재사용한다. `Nicotinyl Alcohol Tartrate` 같은 염·유도체는 등록된 전체 이름을 유지한다. 임의 `C숫자` 계열을 포괄적으로 면제하지 않는다.
- 기존 문서 수집 코드에 명시된 `fatty alcohol(s)`를 유지한다. 이는 임의 수식어를 허용하는 규칙과 구별되는 기존 등록명이다.
- 기존 코드의 `phenoxy/butoxy/amino-ethanol`, `ethanolamine/mono/di/triethanolamine` 및 기존 한국어 대응 사례를 유지한다. 온톨로지에는 추가 비에탄올 화학명 행이 없어 새 온톨로지 이름을 만들지 않았다.
- 기존 무알코올·알코올 프리·non-alcoholic, 맥주효모·맥주 건조효모·건조효모, 와인식초, Chicken/Turkey/Beef ham, 포크레인·그라햄·돼지감자 마스크를 유지했다. 단독 `non-alcoholic/non alcoholic/nonalcoholic`도 [screening.py:153](../app/screening.py#L153)의 명시적 부정 대상으로 보완했다. 이중 부정과 별도 `Alcohol`은 계속 탐지한다.

## 바뀐 테스트 기대값과 사유

| 파일:줄 | 이전 → 현재 | 사유 |
|---|---|---|
| [test_preassess_review_fixes.py:27](../tests/test_preassess_review_fixes.py#L27), [preassess_edition.test.cjs:1710](../tests/preassess_edition.test.cjs#L1710) | `Novelmodifier (Alcohol)`의 `ready` → `supplement`(Node ko/en/id 포함) | 미등록 수식어는 비에탄올 증명이 아니다. |
| [test_preassess_material_rework2.py:113](../tests/test_preassess_material_rework2.py#L113) | `Lanolin/Octyldodecyl/Batyl/Caprylic Alcohol`, `Novelmodifier Alcohol/(Alcohol)`, `지방알코올`, `라놀린 알코올`, `새수식어알콜`, `공업용 알코올` 10개: 일반 증빙 → 인증서 확인 안내 | 요청 목록이나 기존 명시적 등록 이름에 없다. 이 안내는 본심사 증빙 구분이며 사전심사는 보완 제안으로 표현한다. 실제 화학 정체성을 에탄올로 확정한 것이 아니다. |
| [test_preassess_material_tiers.py:61](../tests/test_preassess_material_tiers.py#L61) | `메틸/기타물질 × 공백 유무 × 알코올/알콜` 8개: 비에탄올 기대 → 알코올 확인 | 기존 테스트만으로 새 허용 이름을 만들지 않는다. 허용된 화학명 검사는 원시 정규식 대신 실제 마스킹을 적용하는 `_certificate_name_risk`로 검증한다. |
| [test_preassess_round2.py:328](../tests/test_preassess_round2.py#L328) | `Vinegar crude alcohol`: 식초만 탐지 → 식초와 `ing.ethanol` 탐지 | `crude`는 등록된 비에탄올 이름이 아니므로 같은 문장의 식초가 별도 알코올을 가릴 수 없다. |

`Fatty Alcohol`은 기존 `intake.py`에 명시된 이름이므로 허용을 유지한다. 따라서 기존 round3/4/5의 지방알코올 설명문·단독 이름 기대값은 변경하지 않았다.

[test_preassess_invariants.py:109](../tests/test_preassess_invariants.py#L109)의 `MemoryDB`는 새 온톨로지 일괄 조회에 빈 성분 사전을 반환하도록 확장했다. 측정표의 판정 기대값과 검증 조건은 변경하지 않았다.

이 표는 아래 1차 기록의 “기존 기대값을 변경하지 않았다”는 당시 설명을 대체한다. 원문 예시를 삭제해 실패를 피하거나 정책에 맞지 않는 비탐지 기대를 유지하지 않았다.

## 검증 숫자

모든 pytest와 Node의 Python 호출에 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_RATE_LIMIT_PER_MIN=0`을 적용했다. Python은 `/Users/dany/glhac-wt-residual/.venv/bin/python`을 사용했다. 전체 Python은 저장소의 `tests/run_isolated.sh`와 같은 파일별 격리 방식으로 227파일을 한 차례 실행했다. 전체 실행 중 발견한 테스트 대역/구정책 기대값을 보정한 뒤 해당 2파일과 앞서 실행된 부정 표기 관련 1파일만 격리 재검증했다. 라이브 서버를 요구하는 별도 E2E 스크립트는 대상 서버가 없어 실행 범위에 포함하지 않는다.

| 범위 | 결과 |
|---|---|
| [새 2차 회귀 파일:17](../tests/test_preassess_review2_fixes.py#L17) | **358 passed**. 이름 예시 219개(보완 81·통과 138), 제한 예시 81개의 초안/API 대조, 기존 데이터 22개, 부가 문맥 15개, 메일 15개, DB 조회 1개, 지연 계산 5개 |
| 새 회귀를 수정 전 사본에 적용 | **177 failed / 181 passed**. 당시 코드에서 우회·메일·성능 경로를 재현 |
| 전체 Python 227파일, 초회 1회 | **17,125 passed / 17 failed** — 아래 2파일의 대역/구정책 기대값 |
| 보정 후 3파일 격리 재검증 | **1,148 passed / 0 failed** (`invariants` 80, `round2` 74, `ai_r2_screening` 994) |
| Python 전체 범위의 파일별 최종 집계 | **17,142 passed / 0 failed**, 신규 실패 **0** |
| 전체 Node 605건, 1회 | **596 passed / 기존 9 failed / 신규 실패 0** |
| 기존 Node 실패 2파일 수정 전 대조 | **28 passed / 동일한 9 failed** |
| 메일 육안 확인 | ko/en/id 3개 PDF의 근거표·파일명·원문·한국어 글리프 확인. 8페이지 확인 |
| `git diff --check` | 통과 |

초회 Python 실패 17건은 `MemoryDB.query()`가 새 `IngredientOntology` 조회를 거부한 16건과 `Vinegar crude alcohol`의 구정책 기대값 1건이었다. 측정표 판정은 바꾸지 않고 테스트 대역을 확장했고, 미등록 `crude`의 탐지 기대를 새 방향에 맞췄다. 두 파일 재검증은 각각 80·74건 모두 통과했다. 단독 `non-alcoholic` 부정 대상 보완에 영향을 받는 앞선 스크리닝 994건도 다시 통과했다. **전체 227파일 실행은 1회**이며 초회 실패 로그를 보존했다. 최종 숫자는 중복 실행을 더하지 않고 해당 파일 결과만 대체한 집계이다. [최종 파일별 집계](/private/tmp/material-tiers-review2-tghtv9am/final-results.json), [보정 후 재검증](/private/tmp/material-tiers-review2-tghtv9am/post-full.log).

기존 Node 실패 9개는 `test_aud_intake_ui.cjs`의 신청자 후보 표 3개 언어와 `test_r7_f2_ui.cjs`의 `CERT_EXPIRED`/`CERT_EXPIRY_UNKNOWN` 3개 언어이다. [실패 이름 대조](/private/tmp/material-tiers-review2-tghtv9am/node-failure-comparison.json)에 신규 실패가 없음을 기록했다.

검증 산출물: [전체 Python 진행 로그](/private/tmp/material-tiers-review2-tghtv9am/all-python.log), [파일별 집계](/private/tmp/material-tiers-review2-tghtv9am/all-python-results.json), [전체 Node](/private/tmp/material-tiers-review2-tghtv9am/all-node.log), [수정 전 새 회귀](/private/tmp/material-tiers-review2-tghtv9am/baseline-regressions-final.log), [새 회귀 358건](/private/tmp/material-tiers-review2-tghtv9am/all-python/test_preassess_review2_fixes.log), [보정 파일별 결과](/private/tmp/material-tiers-review2-tghtv9am/post-full-results.json), [이번 코드·테스트 수정만 분리한 패치](/private/tmp/material-tiers-review2-tghtv9am/review2-only.patch).

## 본 앱 반영 필요 목록

이번 수정은 지정 작업 폴더에만 적용했다. 본 앱에는 아래 항목을 별도 이식·검증해야 한다.

1. 공통 스크리너의 **명시적 비에탄올 허용 목록**, 한국어 복합어 탐지, 사케 어간. 기존 온톨로지의 돼지·주류 별칭과 동기화한다.
2. `intake._material_scan_text`의 독립 마스크 제거와 공통 허용 목록 사용(명시 등록된 `fatty alcohol(s)` 유지). 문서 수집에서 위험어를 먼저 지워 버리면 스크리너 수정만으로 해결되지 않는다.
3. `kma_name_only=False`에서도 인니어 `alkohol`의 화학명을 주류로 승격하지 않는 분리 처리. 기존 `Benzyl Alcohol` 부가 문맥의 `mushbooh` 및 직접 온톨로지/E번호·돼지/별도 알코올 판정을 유지한다.
4. `risk_evidence`의 실제 원문 정규화 일치와 일반 알코올 별칭 키 지연 계산.
5. 본 앱이 해당 사전심사 어댑터를 사용하는 경우에만 `material_tiers` 색인 생성·전달, 빠른 확인 괄호 전체 일치, 메일 근거표·None/과거 문자열형 방어를 이식한다. 본심사의 판정 정책 전체를 돼지·알코올 전용으로 바꾸지 않는다.
6. 위 기대값 변경과 358건의 2차 회귀를 함께 반영한다. 최종 확정·거부 권한은 담당자에게 유지한다.

## 7포트 파이프라인 및 작업 경계

지정 CLI를 실제 호출했다. trace `1bd60bb1`에서 Port 1이 `api.openai.com:443` 연결 실패로 `REJECT`를 반환했고 생성·저장된 코드는 없었다. 사용자 AGENTS 지침의 “cli-v2가 실패했을 때 fallback”에 따라 직접 수정했다. [실패 기록](/private/tmp/material-tiers-review2-tghtv9am/pipeline.log). 추가 확인 요청이나 커밋·체크아웃·stash는 수행하지 않았다.

<details>
<summary>1차 검수 당시 기록 — 기대값·숫자는 당시 이력이며 위 2차 결과가 우선한다</summary>

# 사전심사 제한 규칙 검수 1/2 수정 보고

2026-12-16 KST. 작업 대상은 `/Users/dany/glhac-wt-material-tiers`의 시작 시점 미커밋 파일이다. 기존 변경 위에 지적 5건만 수정했다. 돼지·알코올만 사전심사를 제한하고 최종 판정은 담당자가 내리는 정책을 유지했다. 커밋·브랜치 변경·stash 및 본 앱 작업 폴더 수정은 하지 않았다.

**수정 파일·위치**

| 지적 | 변경 위치 | 수정 결과 |
|---|---|---|
| 1. 괄호 안 제한 성분 누락 | [app/preassess_quick_check.py:195](../app/preassess_quick_check.py#L195), [app/screening.py:279](../app/screening.py#L279) | 복합원료의 전체 이름·바깥 이름·하위 결과의 제한을 UID로 중복 없이 병합한다. `소스(알코올)` 등의 상위 행, 전체 제안, 저장 결과와 메일 판정이 일치한다. 공백 뒤 단독 `(Alcohol)` 화학명 접미사는 성분 목록과 구별하며 `Benzyl (Alcohol)`·`Novelmodifier (Alcohol)`을 통과시킨다. 전체 화학명 면제 우선순위는 유지한다. |
| 2. 한국어 복합어·함량 누락 | [app/screening.py:96](../app/screening.py#L96), [app/screening.py:274](../app/screening.py#L274), [app/screening.py:340](../app/screening.py#L340), [app/ontology_seed.py:200](../app/ontology_seed.py#L200), [app/ontology_data.json:8063](../app/ontology_data.json#L8063) | `돈골` 별칭을 시드와 배포 데이터에 추가했다. 돈피·돈골·삼겹살 및 주류 어간의 복합어를 탐지한다. 에탄올 수식어 목록을 공유하고 알코올/알콜 직후 정수·소수 함량을 허용한다. 막걸리·청주 식초와 비에탄올 화학명은 제외한다. |
| 3. 비돼지·비에탄올 오탐 | [app/screening.py:257](../app/screening.py#L257), [app/screening.py:290](../app/screening.py#L290) | 명시적인 비돼지 축종 뒤 `ham`만 마스킹하여 닭·소 등의 본심사 증빙 판단을 보존한다. 건조효모와 하이픈 식초/효모 표기를 허용한다. 인도네시아어 비에탄올 접두사 + `alkohol`은 일반 주류 별칭에서 제외한다. 단독 `Ham`·`Alkohol`, 같은 입력에 따로 들어 있는 제한 원료, 직접 등록된 온톨로지 이름은 계속 탐지한다. |
| 4. 화면·메일·PDF 및 본문 근거 | [app/preassess_reviewer_mail.py:179](../app/preassess_reviewer_mail.py#L179), [app/routers/preassess_edition.py:721](../app/routers/preassess_edition.py#L721), [app/routers/preassess_edition.py:1870](../app/routers/preassess_edition.py#L1870), [app/screening.py:233](../app/screening.py#L233) | 심사원 메일에 `preassessment_verdict=supplement` 행과 판정 열을 포함했다. 초안 PDF에 위험 키워드·문서명·근거 문장·문맥 상태를 출력한다. 근거 추출에 동일한 철자 복원/비에탄올 마스크를 사용하고, 실시간 재탐지된 `risk_keyword`의 UID를 제한 조회로 전달한다. 미재현·부정 선언·근거 없음은 제한으로 승격하지 않는다. |
| 5. 최근 빠른 확인 목록 | [app/routers/preassess_edition.py:122](../app/routers/preassess_edition.py#L122), [app/static/preassess/app.js:207](../app/static/preassess/app.js#L207) | API가 저장된 `recommendation`과 `recommendation_key`를 반환하고 심사원·관리자 표에 판정 열을 표시한다. 과거 레코드의 누락 값은 API에서 null, 화면에서 `—`로 처리한다. 증빙 3구분 건수는 유지한다. |

**추가 회귀 테스트**

- [tests/test_preassess_review_fixes.py:75](../tests/test_preassess_review_fixes.py#L75): Python 180건. 지적에 나온 예시와 반대 사례 118개를 파라미터로 고정하고 탐지 → AI 초안 → 공개 API → 저장 결과 → 결과 메일을 대조한다. 나머지 62건은 하위 제한 합산·UID 중복 제거, 온톨로지 시드/데이터 일치, 축종 증빙 보존, 직접 등록명 보존, 철자 분리 본문, 등록 UID/E번호/note, 심사원 메일 판정, 3개 언어 PDF, 최신 목록/과거 레코드를 검사한다.
- [tests/preassess_edition.test.cjs:1683](../tests/preassess_edition.test.cjs#L1683): Node 39건 추가. 심사원/관리자 × 3개 언어 × 통과/보완/과거 기록의 목록 판정 18건, 괄호 예시 7개 × 3개 언어의 상위·하위 결과 표시 21건이다.
- 추가 회귀를 수정 전 사본에 실행한 결과: **104 failed / 76 passed**. 수정 후 **180 passed**. 음성 사례를 포함한 기존 테스트의 기대값은 변경하지 않았다.

**실행 결과**

모든 pytest 실행에 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_RATE_LIMIT_PER_MIN=0`을 적용했고, Python은 `/Users/dany/glhac-wt-residual/.venv/bin/python`을 사용했다. Node의 Python 호출에도 같은 실행 파일을 지정했다.

| 범위 | 결과 |
|---|---|
| 관련 Python 7파일 | **1,816 passed**, 8 warnings |
| 사전심사 Node 화면 테스트 | **303 passed**, 0 failed |
| 전체 Python `tests/test_*.py` 226파일, CI와 동일한 파일별 격리 1회 | **16,783 passed / 1 failed**, 총 16,784건. 실패는 아래 성능 경계 1건 |
| 성능 보정 후 실패 파일 재검증 | **1,459 passed**, 0 failed |
| 성능 보정 후 관련 Python 7파일 재검증 | **1,816 passed**, 0 failed |
| Python 전체 범위의 파일별 최종 집계 | **16,784 passed / 0 failed** — 초회 결과에 실패 파일 재검증 결과를 반영 |
| 전체 Node `tests/*.cjs` | **596 passed / 9 failed**, 총 605건 |
| Node 실패 파일 2개 수정 전 재현 | **28 passed / 동일한 9 failed**, 총 37건 |
| PDF 육안 확인 | ko/en/id 초안 및 심사원 메일 PDF 6개·9페이지: 판정 열, 원료별 판정, 본문 근거, 줄바꿈 확인 |
| `git diff --check` | 통과 |

전체 검사 로그는 [검증 폴더](/private/tmp/material-tiers-review.TDRMrE)에 보관했다. [파일별 Python 초회 결과](/private/tmp/material-tiers-review.TDRMrE/all-python-results.json), [전체 Python 진행/요약](/private/tmp/material-tiers-review.TDRMrE/all-python.log), [전체 Node](/private/tmp/material-tiers-review.TDRMrE/all-node.log), [수정 전 Node 재현](/private/tmp/material-tiers-review.TDRMrE/baseline-node.log), [성능 보정 후 실패 파일 재검증](/private/tmp/material-tiers-review.TDRMrE/package-after-guard.log), [성능 보정 후 관련 Python](/private/tmp/material-tiers-review.TDRMrE/related-after-guard.log), [수정 전 신규 회귀](/private/tmp/material-tiers-review.TDRMrE/baseline-regressions-final.log)를 참조할 수 있다.

초회 전체 실행에서 `test_package_autofill.py::test_p1_200k_numeric_metadata_is_pending_within_three_seconds[1 -reprocess]`가 **3.117초 > 3.0초**로 실패했다. 새 한국어 알코올 패턴이 관련 없는 긴 숫자 입력까지 검사하지 않도록 [app/screening.py:340](../app/screening.py#L340)에 필수 문자열 사전 검사를 추가했다. 이 검사는 정규화된 키에서 에탄올/알코올/알콜의 존재를 확인하며 철자 복원이나 함량 탐지 규칙을 바꾸지 않는다. 테스트 파일이나 3초 상한, `GLHAC_PERF_SCALE`은 변경하지 않았다. 이후 해당 파일 **1,459건 모두 통과**했다. 전체 226파일 실행은 한 번이며, 실패 때문에 해당 파일과 관련 7파일만 재검증했다. 초회 실패 로그는 그대로 보존했다.

최종 신규 실패는 **0건**이다. 남은 기존 Node 실패는 `test_aud_intake_ui.cjs`의 신청자 후보 화면 3개 언어 3건과 `test_r7_f2_ui.cjs`의 `CERT_EXPIRED`/`CERT_EXPIRY_UNKNOWN` 표시 3개 언어 6건이다. 수정 전 현재 작업 트리 사본에서도 같은 테스트 이름·오류가 재현됐다. [실패 항목 대조 JSON](/private/tmp/material-tiers-review.TDRMrE/node-failure-comparison.json), [파일별 최종 집계](/private/tmp/material-tiers-review.TDRMrE/final-results.json), [이번 수정만 분리한 패치](/private/tmp/material-tiers-review.TDRMrE/review-only.patch)를 함께 남겼다.

**본 앱 반영 필요**

`main` 참조의 파일은 읽기만 했으며 수정하거나 체크아웃하지 않았다. 현재 main의 스크리너 구조가 이 사전심사 작업 트리와 다르므로 전체 파일 덮어쓰기 대신 아래 규칙을 별도로 이식·검증해야 한다.

1. `screening.py`의 한국어 복합어 탐지 어간, 에탄올 수식어·함량 경계 및 괄호 속 성분과 화학명 접미사 구분.
2. `ontology_seed.py`·`ontology_data.json`의 `ing.pork` 돈골 별칭과 기존 돼지·주류 별칭/복합어 탐지의 동기화.
3. 비돼지 축종 `ham`, 건조효모·식초/효모 하이픈, 인도네시아어 비에탄올 `alkohol` 구분. 단독 위험어·별도 제한 원료·직접 온톨로지 등록명 보존까지 함께 검증.
4. 본문 위험 탐지와 근거 추출의 `_name_keys` 철자 복원/마스크 일치 및 실시간 재현 UID 보존. 본 앱의 해당 근거 소비 경로에 맞춰 이식.

사전심사 전용 빠른 확인·메일·PDF·목록의 이번 UI/API 변경은 이 보고서의 대상 작업 폴더에만 적용했다. 본 앱의 판정 정책을 사전심사 정책으로 바꾸는 이식은 포함하지 않는다.

**7포트 파이프라인**

지정 CLI를 실제 호출했으나 Port 1에서 `api.openai.com:443` 호스트 연결 실패로 `REJECT`를 반환했다. 사용자 AGENTS 지침의 “cli-v2가 실패했을 때 fallback”에 따라 직접 수정했다. [원문 로그](/private/tmp/material-tiers-review.TDRMrE/pipeline.log).

</details>
