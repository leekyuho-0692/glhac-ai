# 본 앱 돼지·알코올 탐지 규칙 이식

작업 기준: `/Users/dany/glhac-wt-material-hotfix`, `hotfix/halal-material-tiers`, `8e84d8d493494151923a0fca0025e9efbb7ea42d`. 출처는 사전심사판 `d045ccc0cb0b832fa826b6324d886ef8d3623bdd`와 [검수 보고서의 본 앱 반영 필요 목록 1~6](/Users/dany/glhac-wt-material-tiers/docs/preassess_restrictions_review_fix1.md). 커밋·브랜치 변경·stash는 하지 않았다.

사전심사의 돼지·알코올 제한, 최신 오디터 승인 우선, 본심사의 `none / certificate / source_documents` 3구분을 유지했다. 공통 탐지 수정에 따른 원료별 증빙 재분류는 본심사에도 적용한다. 예를 들어 `Benzil Alkohol`은 주류가 아니며 `소스 (알코올)`은 알코올 확인 대상이다.

## 변경 파일과 위치

| 파일:줄 | 변경 내용 |
|---|---|
| [app/screening.py:96](../app/screening.py#L96) | 돈피·돈골·삼겹살 및 와인·맥주·소주·위스키·브랜디·막걸리·사케의 복합어 어간 탐지. 단독 `non-alcoholic` 부정 처리도 확정 규칙으로 동기화했다. |
| [app/screening.py:247](../app/screening.py#L247) | 비돼지 축종 뒤 `ham`만 가린다. 축종 자체의 본심사 증빙은 남긴다. 건조효모, 막걸리·청주 식초, 하이픈 식초·효모 마스크를 반영했다. |
| [app/screening.py:255](../app/screening.py#L255) | 명시된 비에탄올 12계열의 영문·인니어·한국어 이름, 기존 `fatty alcohol(s)`, 기존 데이터 section f의 등록명 22개와 기존 에탄올아민 계열을 공유한다. 임의 수식어나 임의 탄소수 계열을 통째로 면제하던 처리를 제거했다. |
| [app/screening.py:327](../app/screening.py#L327), [355](../app/screening.py#L355) | 명시 허용 이름을 먼저 가린 뒤 괄호를 분리한다. 그 외 한국어 알코올 복합어·함량은 탐지한다. |
| [app/screening.py:390](../app/screening.py#L390), [565](../app/screening.py#L565) | 일반 주류 별칭 `alkohol`만 비에탄올 화학명에서 분리한다. 부가 문맥으로 `kma_name_only=False`가 되어도 주류로 승격하지 않는다. 직접 등록 정체성·E번호·별도 위험어 및 `Benzyl Alcohol`의 기존 문맥상 `mushbooh` 판정은 유지한다. |
| [app/screening.py:219](../app/screening.py#L219), [1192](../app/screening.py#L1192) | `risk_evidence`와 `screen_text`에 pre와 동일한 `_CONTEXT_PHRASES`를 적용했다. `개업연월일`·띄어 쓴 `개 업 일`, `roll stock`, `Probability`를 제외하되 같은 문장의 실제 위험어와 원문 증거는 남긴다. |
| [app/intake.py:1324](../app/intake.py#L1324), [2453](../app/intake.py#L2453) | 독립 비에탄올 정규식을 제거하고 공통 허용 목록으로 교체했다. 기존 길이 유지 마스킹과 `fatty alcohol(s)`를 보존했다. |
| [app/ontology_seed.py:200](../app/ontology_seed.py#L200), [app/ontology_data.json:8063](../app/ontology_data.json#L8063) | 누락된 `돈골`을 시드와 배포 데이터에 함께 추가했다. 나머지 요청 별칭은 시작 커밋에 이미 있었다. |
| [tests/test_preassess_restrictions.py:130](../tests/test_preassess_restrictions.py#L130) | pre의 기본 제한·1차·2차 회귀를 본 앱의 탐지기, 문서 수집, 경로 평가/API에 맞게 이식했다. 최초 이식 563건, 1차 검수 추가 37건, 이번 2차 검수 추가 103건으로 총 703건. |
| [tests/test_preassess_restrictions.py:242](../tests/test_preassess_restrictions.py#L242) | 요청 대표 21개를 실제 원료 등록 → 사전심사 경로 전이 → 본심사 증빙 요청 유지까지 확인한다. |

`material_tiers.py`의 제한 어댑터와 일괄 색인, `state_machine.assess_pathway`의 색인 전달은 이미 갖춰져 있어 변경하지 않았다. E번호 원료 3건의 온톨로지 SELECT 1회를 [회귀:293](../tests/test_preassess_restrictions.py#L293)으로 확인했다. 본 앱에 없는 pre 전용 빠른 확인·메일·PDF API는 추가하지 않았다. 검수 후 추가한 공통 탐지 보완의 역이식 범위는 아래에 정리했다.

## 사전심사판 역이식 필요

이 작업에서는 `/Users/dany/glhac-wt-material-tiers`를 수정하지 않았다. 아래는 2차 검수 5건까지 반영한 최종 역이식 범위다. 이전 버전의 `_norm_key(text)` 선행 호출과 공백만 남기는 마스킹을 그대로 이식하면 안 된다. 함수·상수 이름을 기준으로 적용하며, 사전심사의 돼지·알코올 제한, 최신 오디터 승인 우선, 본심사 증빙 3구분을 유지한다.

| 지적 | 본 앱 변경 diff 위치 | 사전심사판에 반영할 내용 | 회귀 위치 |
|---|---|---|---|
| 1. `1` 동형문자 복원 보존 | [screening.py:1054](../app/screening.py#L1054) `analyze_text_risk`, [1199](../app/screening.py#L1199) `screen_text`, `_name_keys` | `screen_text`는 원문과 `mask_non_ethanol=True`를 전달한다. `_name_keys`가 `one="i"`와 `one="l"`을 각각 만든 뒤 화학명을 가린다. 원료별 호출의 기본값은 `False`여서 기존 KMA 문맥 판단을 유지한다. | [동형문자 회귀](../tests/test_preassess_restrictions.py#L504): `ta11ow`, `ge1atin`, `co11agen`, `ethano1`, `a1cohol`, `1ard`, 비에탄올 이름과 혼합한 문서도 검사 |
| 2. 마스킹 후 부정 전파 차단 | [screening.py:219](../app/screening.py#L219) `_mask_with_boundary`, `risk_evidence`, `screen_text`; [intake.py:1325](../app/intake.py#L1325) `_material_scan_text` | 비에탄올 이름과 `_CONTEXT_PHRASES`를 가릴 때 첫 비개행 문자를 `;`로 남긴다. 나머지는 공백으로 치환하되 길이와 LF·CRLF 위치를 보존한다. 원문 증거는 유지하고 실제 `no pork` 같은 부정은 계속 인정한다. | [부정 전파 회귀](../tests/test_preassess_restrictions.py#L528): `no Benzyl Alcohol pork`, `no Benzyl Alcohol ethanol`, `without Cetyl Alcohol lard`, `no Probability pork`와 문맥 혼합; [위치 보존](../tests/test_preassess_restrictions.py#L448) |
| 3. 비돼지 축종의 본심사 위험도 유지 | [screening.py:98](../app/screening.py#L98) `_HIGH2_WORDS`; [material_tiers.py:214](../app/material_tiers.py#L214) `_SOURCE_CHECK`, `_CERTIFICATE_CHECK` | `turkey`에 더해 `duck / mutton / lamb`을 위험어와 유래 확인에 동기화한다. `_CERTIFICATE_CHECK`에는 이 세 축종이 이미 있으므로 유지한다. 축종 뒤 `ham`의 비돼지 구분과 사전심사 통과는 유지하되 본심사는 `NEEDS_EVIDENCE / mushbooh / high`, `certificate`가 필수다. | [축종 8건](../tests/test_preassess_restrictions.py#L411), [경로 전이와 증빙 유지 4건](../tests/test_preassess_restrictions.py#L426) |
| 4. 역순 INCI 시작·끝 경계 제한 | [screening.py:314](../app/screening.py#L314) `_NON_ETHANOL_ALCOHOLS`, `_without_non_ethanol_alcohols`, `_name_keys`; [material_tiers.py:258](../app/material_tiers.py#L258) `_certificate_name_risk` | 역순 이름은 입력 시작 또는 `; / + ( [`·개행 뒤에서만 허용한다. 앞이 쉼표면 목록이므로 가리지 않는다. 뒤의 여는 괄호는 `(2.5%)`처럼 숫자·백분율만 있는 경우로 제한한다. 다른 단어·쉼표·불확실한 괄호 부연은 탐지한다. 화학명 구분은 구두점 제거 전에 수행한다. | [목록 회귀](../tests/test_preassess_restrictions.py#L362): `Water, Alcohol, Cetyl`, `Alcohol, Benzyl (Benzoate)` 포함; [단일 역순 이름 유지](../tests/test_preassess_restrictions.py#L391) |
| 5. 한국어 유도체 띄어쓰기 | [screening.py:327](../app/screening.py#L327) `_NON_ETHANOL_ALCOHOLS` | `페녹시 / 부톡시 / 아미노` + `에탄올`, `모노 / 디 / 트리` + `에탄올아민` 사이에 선택적 공백을 허용한다. 에탄올아민은 `(?:(?:모노\|디\|트리)\s*)?에탄올아민`으로 공백을 접두어 그룹 안에 둔다. 접두어 없는 긴 공백을 반복 탐색하지 않으며 단독·별도 에탄올은 계속 탐지한다. | [유도체 18건](../tests/test_preassess_restrictions.py#L557): 붙임·공백·탭 및 별도 에탄올 혼합을 탐지·증거·제한·증빙·intake에서 확인; [20만 자 시간 제한 18건](../tests/test_package_autofill.py#L1799) |

이전 검수의 목록 예시 8개, 단일 역순 이름, `Phenyl\nEthyl Alcohol`·`Alcohol,\nCetyl`의 LF·CRLF, 엔대시·전각 화학명 회귀도 유지했다. 줄 위치 회귀 4건은 첫 문자 `;`를 기대하도록 갱신했다.

`_CONTEXT_PHRASES`의 세 정규식과 사유 코드는 pre와 동일하다. 다만 이번에 바뀐 경계 보존 치환은 `risk_evidence`와 `screen_text` 양쪽 모두 역이식해야 한다. 문서 응답의 `context_exclusions`와 원문 증거를 유지한다.

[운영 비교 회귀 48건](../tests/test_preassess_restrictions.py#L596)은 `git show 8e84d8d:app/screening.py`를 임시 모듈로 실행하고, 같은 온톨로지·목록으로 대표 입력 16개 × `screen_text / screen_merged / analyze_text_risk`를 비교한다. 키워드 위험도·verdict·severity·v1_risk의 하락을 금지하고 실제 돼지·라드·베이컨의 `haram / BLOCK` 및 위험 UID도 유지한다. `Duck/Mutton/Lamb ham`의 운영 당시 돼지 오탐 `haram`은 정책상 `mushbooh`로 정정하지만, 위험도는 같은 `high`이며 인증서 요구를 별도로 강제한다.

## 2차 검수 지적 5건 수정 검증

이번 수정은 `app/screening.py`, `app/intake.py`, `app/material_tiers.py`, `tests/test_preassess_restrictions.py`와 이 문서에만 추가했다. 시작 시 이미 있던 온톨로지·테스트 변경을 보존했다.

회귀 파일은 600건에서 **703건**으로 늘었다. 추가 **103건**은 역순 INCI 10건, 축종 판정·API 9건, 동형문자 6건, 부정 경계 8건, 명시적 부정 보존 4건, 한국어 유도체 18건, 운영 비교 48건이다. 기존 LF·CRLF 마스킹 회귀 4건의 기대값만 첫 비개행 문자 `;`로 변경했다. 기존 위험어 목록을 순회하는 테스트에도 `duck/mutton/lamb` 3건이 자동 추가되어 전체 수집 건수의 증가는 **106건**이다.

실행기는 `/Users/dany/glhac-wt-residual/.venv/bin/python`이며, 관련·전체 실행 모두 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_NOTIFY_WORKER=0 GLHAC_RATE_LIMIT_PER_MIN=0`을 사용했다.

| 범위 | 결과 |
|---|---|
| 관련 최초 Python 9파일 | **2,930 passed / 0 failed**, 87.92초 |
| 사전심사 제한 회귀 파일 | **703 passed / 0 failed** |
| `8e84d8d` 실제 코드와 비교 | **48 passed / 0 failed** |
| Python 전체 `tests/`, 요청대로 1회 | **15,414 passed / 112 failed / 1 skipped**, 총 **15,527건**, 1,534.22초(25분 34초) |
| 전체 실패 이름 대조 | **기존 111건 전부 일치 / 신규 성능 실패 1건** |
| 성능 보완 후 관련 9파일 + 시간 제한 18건 | **2,948 passed / 0 failed**, 105.15초 |
| 성능 보완 후 운영 비교 | **48 passed / 0 failed** |
| 신규 성능 실패 재검증 | **해소 1건 / 미해결 신규 0건**, 해당 테스트 0.604초(픽스처 포함) |
| 코드 무결성·정책 보존 | Python·JSON 291파일은 각각의 전체·관련 실행 중 변경 없음. 사전심사판 566파일·Git 상태 동일. HEAD·브랜치·stash·index 모두 동일 |

전체 실행에서 `test_p1_200k_numeric_metadata_is_pending_within_three_seconds[ -reprocess]`가 3초 제한을 넘긴 **85.108초**로 실패했다. 한국어 에탄올아민 패턴의 공백이 선택적 접두어 밖에 있어 긴 공백 입력의 각 위치에서 반복 탐색하던 원인이다. 전체 실행을 마친 뒤 공백을 접두어 그룹 안으로 옮기는 한 줄 수정을 적용했고, 관련 2,930건과 기존 20만 자 시간 제한 18건을 다시 실행해 **2,948건 전부 통과**했다. 18건 모두 내부 처리 3초 조건을 통과했다. 전체 실행의 원래 112건 실패 기록은 보존했으며, 마지막 한 줄 수정 이후에는 관련 재검증을 수행하고 전체 재실행은 하지 않았다.

검증 산출물: [전체 로그](/private/tmp/material-review2-fix.4AXhng/full.log), [전체 JUnit](/private/tmp/material-review2-fix.4AXhng/full.xml), [전체 실패·무결성 대조](/private/tmp/material-review2-fix.4AXhng/full-audit.json), [최종 관련 로그](/private/tmp/material-review2-fix.4AXhng/related-final.log), [최종 관련 JUnit](/private/tmp/material-review2-fix.4AXhng/related-final.xml), [최종 재검증·Git 대조](/private/tmp/material-review2-fix.4AXhng/final-audit.json), [운영 및 수정 전 결과](/private/tmp/material-review2-fix.4AXhng/production-comparison-before.json), [이번 코드·테스트 변경만의 diff](/private/tmp/material-review2-fix.4AXhng/review2-code-fixes.patch).

## 검수 지적 4건 수정 검증

지적 4건을 수정했고 회귀 **37건**을 추가했다. 쉼표·항목 경계 19건, Turkey 3건, 줄바꿈·유니코드 8건, 문맥 제외 7건이다. 기존 회귀 파일의 563건과 기대값은 그대로 유지했다. 항목 경계를 앞당겨 가릴 때 부정어가 다음 에탄올까지 번지지 않는지는 [별도 회귀](../tests/test_preassess_restrictions.py#L391)로 확인했다.

관련 테스트를 통과한 뒤 `tests` 전체를 **1회** 실행했다. 두 실행 모두 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_NOTIFY_WORKER=0 GLHAC_RATE_LIMIT_PER_MIN=0`과 `/Users/dany/glhac-wt-residual/.venv/bin/python`을 사용했다.

| 범위 | 최종 결과 |
|---|---|
| 관련 Python 9파일 | **2,824 passed / 0 failed**, 84.42초 |
| 이번 추가 회귀 | **37 passed / 0 failed**, 전체 실행에서도 동일 |
| `test_preassess_restrictions.py` 전체 | **600 passed / 0 failed** |
| Python 전체 `tests/`, 1회 | **15,309 passed / 기존 111 failed / 1 skipped**, 총 **15,421건**, 1,417.83초(23분 37초) |
| 이전 전체 실행과 실패 이름 대조 | **111건 전부 일치 / 신규 실패 0 / 해소된 기존 실패 0** |
| 실행 중 소스·테스트 무결성 | **411파일 모두 동일** |
| 사전심사판 보존 | **666파일 모두 동일**, Git 상태 동일 |
| 커밋·브랜치·stash | 시작 시점과 모두 동일 |

전체 실행 건수는 이전 15,383건보다 38건 늘었다. 새 회귀 37건과 기존 위험어 매개변수 테스트에 자동 추가된 `turkey` 1건이다. 기존 실패는 `test_kepkaban301_aliases_ko` 95건, `test_ocr_worker` 3건, `test_staff_change_notify` 13건이며, 이전 이식 실행과 검수 기준의 실패 목록이 동일함을 확인했다.

검증 산출물: [전체 로그](/private/tmp/material-review-fix.i0P0Bk/full.log), [전체 JUnit](/private/tmp/material-review-fix.i0P0Bk/full.xml), [관련 테스트 로그](/private/tmp/material-review-fix.i0P0Bk/related-final.log), [실패·파일·Git 대조 결과](/private/tmp/material-review-fix.i0P0Bk/final-audit.json), [이번 코드·회귀 변경 diff](/private/tmp/material-review-fix.i0P0Bk/review-code-fixes.patch), [문맥 문구 AST 대조](/private/tmp/material-review-fix.i0P0Bk/context-sync.json).

## 바뀐 기대값과 사유

기존 본 앱 테스트의 기대값을 수정한 건수는 **0**이다. 아래 변경은 시작 커밋의 실제 판정과 확정된 규칙을 대조한 값이며 새 회귀로 고정했다.

- 대표 21개 중 누락 8개는 통과 → 보완이다. 미등록 수식어·괄호 때문에 알코올이 지워지거나 한국어 위험 어간이 복합어에서 누락되던 것을 수정했다.
- `Benzil Alkohol`, `Chicken ham` 2개는 보완 → 통과다. 비에탄올·비돼지 오탐 수정이며 `Chicken ham`의 본심사 인증서 요구는 유지된다.
- `Lanolin/Octyldodecyl/Batyl/Caprylic Alcohol`, `Novelmodifier Alcohol/(Alcohol)`, `지방알코올`, `라놀린 알코올`, `새수식어알콜`, `공업용 알코올` 10개 및 `메틸/기타물질 × 공백 유무 × 알코올/알콜` 8개는 일반 증빙 → 인증서 확인 안내다. 확정 허용 목록 밖이므로 알코올 확인을 요청하며, 미상 화학물질의 정체성을 에탄올로 확정하는 의미는 아니다. [기대값 회귀:333](../tests/test_preassess_restrictions.py#L333)
- `Vinegar crude alcohol`은 식초와 별도 `ing.ethanol`을 함께 탐지한다. `crude`는 허용 화학명 접두사가 아니다. [회귀:340](../tests/test_preassess_restrictions.py#L340)

### 대표 21개

이름 단독 입력의 실제 판정이다. 통과는 사전심사 보완 대상이 아니라는 뜻이며 본심사 증빙 면제를 뜻하지 않는다.

| 원료 | 시작 커밋 사전심사 | 수정 후 사전심사 | 본심사 증빙 (이전 → 이후) |
|---|---|---|---|
| 소스 (알코올) | 통과 | 보완 | `source_documents` → `certificate` |
| Sauce (Alcohol) | 통과 | 보완 | `source_documents` → `certificate` |
| contains alcohol | 통과 | 보완 | `source_documents` → `certificate` |
| 곡물발효알코올 | 통과 | 보완 | `source_documents` → `certificate` |
| 사케향 | 통과 | 보완 | `source_documents` → `certificate` |
| 돈피젤라틴 | 통과 | 보완 | `certificate` → `certificate` |
| 레드와인 | 통과 | 보완 | `certificate` → `certificate` |
| 삼겹살시즈닝 | 통과 | 보완 | `source_documents` → `certificate` |
| 벤질알코올 | 통과 | 통과 | `source_documents` → `source_documents` |
| Benzyl Alcohol | 통과 | 통과 | `none` → `none` |
| Benzil Alkohol | 보완 | 통과 | `certificate` → `none` |
| 세틸알코올 | 통과 | 통과 | `source_documents` → `source_documents` |
| 무알코올 | 통과 | 통과 | `source_documents` → `source_documents` |
| 맥주효모 | 통과 | 통과 | `source_documents` → `source_documents` |
| 와인식초 | 통과 | 통과 | `source_documents` → `source_documents` |
| Chicken ham | 보완 | 통과 | `certificate` → `certificate` |
| 젤라틴 | 통과 | 통과 | `certificate` → `certificate` |
| 닭햄 | 통과 | 통과 | `certificate` → `certificate` |
| 포크레인 | 통과 | 통과 | `source_documents` → `source_documents` |
| 그라햄밀가루 | 통과 | 통과 | `none` → `none` |
| 정제수 | 통과 | 통과 | `none` → `none` |
## 최초 이식 검증

모든 Python/Node의 Python 호출에 `PYTHONDONTWRITEBYTECODE=1 GLHAC_DEV=1 GLHAC_NOTIFY_WORKER=0 GLHAC_RATE_LIMIT_PER_MIN=0`을 적용했다. 실행기는 `/Users/dany/glhac-wt-residual/.venv/bin/python`이다.

| 범위 | 결과 |
|---|---|
| 관련 Python 10파일 | 3,957 passed |
| 검수 보고서의 증빙 기대값 추가 회귀 | 19 passed; 앞 실행과 중복 없는 추가 사례. 관련 최종 범위 합계 3,976건 |
| 대표 21개 | 수정 후 21 passed. 시작 커밋 임시 사본에서 10 failed / 11 passed로 결함 재현 |
| Python 전체 `tests/`, 1회 | **15,271 passed / 기존 111 failed / 1 skipped**, 총 15,383건. 1,406.57초(23분 26초) |
| 신규 회귀 파일의 전체 실행 결과 | **563 passed / 0 failed** |
| 기존 실패 이름 대조 | **111건 전부 일치 / 신규 실패 0 / 해소된 기존 실패 0** |
| Node 전체 `tests/*.cjs`, 1회 | 312 passed / 기존 10 failed / 신규 0. 실패 2파일을 시작 커밋 사본에서 재현해 이름이 모두 일치 |
| 소스/테스트 해시 및 diff 검사 | 전체 실행 중 **411파일 모두 동일**. 종료 후 새 회귀 파일의 EOF 빈 줄만 정리했고 AST 동일성을 확인했다. 추적 파일과 신규 파일의 diff 공백 검사 모두 통과 |

초기 신규 회귀 실행은 543 passed / 1 failed였다. 새 보존 테스트에서 미등재 원료의 기존 결과 코드를 `REVIEW`로 잘못 적은 것이며, 기존 동작인 `NEEDS_EVIDENCE`로 바로잡아 관련 실행에서 통과했다. 제품 판정을 이에 맞춰 바꾸지 않았다.

기존 실패 기준은 `/private/tmp/glhac-review2-fix/full.xml`의 111건이다. 해당 검증 manifest의 19개 파일 SHA-256이 시작 커밋과 전부 일치한다. 실패는 `test_kepkaban301_aliases_ko` 95건, `test_ocr_worker` 3건, `test_staff_change_notify` 13건이다.

검증 산출물: [전체 로그](/private/tmp/material-restrictions-port.NprYJk/full.log), [전체 JUnit](/private/tmp/material-restrictions-port.NprYJk/full.xml), [관련 회귀](/private/tmp/material-restrictions-port.NprYJk/related.log), [대표 예시 이전/이후](/private/tmp/material-restrictions-port.NprYJk/changed-expectations.json), [시작 커밋 대표 21개](/private/tmp/material-restrictions-port.NprYJk/baseline-representative.log), [실패 이름 대조](/private/tmp/material-restrictions-port.NprYJk/failure-comparison.json), [Node 로그](/private/tmp/material-restrictions-port.NprYJk/node.log).

## 파이프라인

지정 cli-v2를 실제 호출했다. trace `c2e48fca`에서 Port 1이 `api.openai.com:443` DNS/연결 실패로 `REJECT`를 반환했고 생성·저장된 코드는 없다. 사용자 AGENTS.md의 “cli-v2가 실패했을 때 fallback”에 따라 직접 이식했다. [파이프라인 로그](/private/tmp/material-restrictions-port.NprYJk/pipeline.log)

이번 검수 수정에도 cli-v2를 호출했다. trace `50876884`에서 Port 1이 같은 `api.openai.com:443` DNS/연결 실패로 `REJECT`를 반환했다. 코드 생성·저장 없이 중단되어 같은 fallback 규칙으로 수정했다.

2차 검수 5건 수정에서도 cli-v2를 호출했다. trace `2f07ecf3`에서 Port 1이 같은 DNS/연결 실패로 `REJECT`를 반환해 코드 생성·저장 없이 종료했다. 사용자 AGENTS.md의 실패 시 fallback 허용에 따라 직접 수정했다.
