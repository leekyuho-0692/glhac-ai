**사전심사 3차 검수 수정 1회차 — B1~B4·m1~m5**

2026-12-11, `/Users/dany/glhac-wt-preassess-ed`, `feat/preassess-edition`, 기준 HEAD `5589a17`.
요청 범위의 파서·근거 보존·원재료 표시·접수 처리를 수정했다. 관련 Python 테스트와 화면 테스트 170개를 통과했다. 신규 검수 회귀는 128개다. 모든 변경은 미커밋 작업 트리에 있으며 전체 CI와 배포는 실행하지 않았다.

7포트 CLI를 먼저 호출했다. Port 1이 API 키 누락 HTTP 401로 REJECT(`d2ac3345`)를 반환하여 파일을 만들지 못했다. 제공된 AGENTS.md의 “cli-v2가 실패했을 때 fallback”에 따라 직접 수정했다. 파이프라인 검수를 통과했다는 의미의 COMMIT 판정이나 Git 커밋은 없다.

**항목별 수정과 검증**

| 항목 | 원인 대응 및 최종 동작 | 구현 위치 | 검증 |
| --- | --- | --- | --- |
| B1 | 값 뒤의 기준/Detection limit까지 규제 한도로 취급하고 재추출 일치를 강제하던 경로를 수정했다. 이름~값 사이 수식어만 한도로 처리하고 결과 뒤의 기준은 limit, Detection limit는 lod로 보존한다. 시험용액의 농도만 다른 파라미터에 붙지 않도록 차단한다. 전문의 같은 줄/표 행 또는 300자 근거로 저장을 검사하며, 미확인 할랄 값은 수치·이전 fail·“원문 근거 미확인”을 남기고 review로 둔다. | [app/intake.py:2581](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2581), [app/intake.py:2537](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2537), [app/main.py:6941](/Users/dany/glhac-wt-preassess-ed/app/main.py:6941) | Gemini 7종, GC-FID/PCR 다열, excerpt 밖 페이지, 단위/소수 표기, 3% Acetic acid·10% Ethanol, 반복 재처리의 기존 fail 보존 |
| B2 | 원문에 있는 기존 만료일과 필드 메타를 보존한다. 비었거나 원문에 없는 값만 확실한 후보 1종으로 보충한다. 서로 다른 후보가 동률이면 채우지 않고 후보/기존값을 남긴다. 인니어·한영 병기·thru/through 라벨, 영문/인니어 월, 한국어/숫자 날짜와 Issue/Expiry 열 위치를 처리한다. | [app/intake.py:3135](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3135), [app/intake.py:3190](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3190), [app/cert_verify.py:141](/Users/dany/glhac-wt-preassess-ed/app/cert_verify.py:141) | Gemini 4종, 열 순서 반전, 밀락골드 문구, 라벨 없는 기존 날짜, 모호/무효 후보, 잘못된 날짜 문자열 |
| B3a | processing_aid는 제목·파일명·제품명과 MSDS 1절의 표시된 용도로 판단한다. 본문 전체의 Fipronil·잔류농약 항목 검색을 제거했다. | [app/preassess_materials.py:51](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:51) | Pesticide residue/Fipronil ND는 product 및 요청 유지, 용도(Recommended use): 소독제는 processing_aid |
| B3b | 요청된 동물/지방산/유도체 어휘를 _SOURCE_CHECK에 추가했다. 온톨로지 위험 및 검사 실패를 먼저 확인하고 포장재 저위험은 전체 이름 허용식 fullmatch로 제한했다. 등급·숫자 접미와 지정 예시를 지원한다. | [app/preassess_materials.py:110](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:110) | 허용 예시 14종, sorbitan monooleate·Chitosan·animal fat·PE + EBS 등 13종 기원 확인 |
| B3c | 동일 해시는 정상 파싱·추출량 순으로 대표를 정하되 모든 사본의 후보·표·위험 hit·측정 관측·용도를 합집합으로 모은다. 같은 근거와 hit는 중복 표시하지 않는다. 모든 사본의 저장 측정값이 최악 판정과 revision에 참여하며 product 용도가 하나라도 있으면 유지한다. | [app/routers/preassess_edition.py:309](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:309), [app/routers/preassess_edition.py:378](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:378), [app/preassess_materials.py:221](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:221) | 첫 사본 OCR 오류, 후속 Collagen/Lard, 첫 사본 fail, product/processing_aid 혼합, 관측/기존 hit 중복 제거 |
| B3d | 동명 원료의 명시된 제조사/공급사 차이를 행 식별에 포함했다. 이름만 같은 인증서를 다른 제조사 행으로 확장하지 않는다. 위험 이름이 포함된 동의어 충돌은 이름별로 분리해 남기고 같은 이름·제조사의 반복 행은 출처를 합친다. 화면과 업체 요청에 제조사/공급사를 표시한다. | [app/preassess_materials.py:221](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:221), [app/routers/preassess_edition.py:683](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:683) | Maker A/B, 공급사 A/B, Polyethylene/Lard, Water/Lard 및 29종 충돌 별칭 |
| B3e | 제품명과 같아도 재료 표의 원재료 행을 유지한다. “제품명과 동일(반제품/자사 제조 여부 확인)” 표식을 추가하고 자사 제품의 업체 인증서 요청에서만 제외한다. 기존 BLOCK은 초안 reject에 그대로 반영한다. | [app/preassess_materials.py:221](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:221), [app/static/preassess/i18n.json:1](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/i18n.json:1) | 단일 원료 Lard 제품, 게피르/Form.5, 과거 product_material_conflict 표식 복구 |
| B3f | 제조보고서 좌·우 열과 번호 없는 후속 행을 읽는다. 종료는 완전한 머리글 셀로 제한했다. 미판독·불완전 괄호·번호 누락·명시 행 수 불일치는 근거를 남기고 composition_read=False로 처리한다. OCR 각주/포장 설명의 모호한 조각도 unread_rows에 보존한다. 결정론 결과가 비면 기존 AI 경로를 사용한다. | [app/manufacturing_report.py:24](/Users/dany/glhac-wt-preassess-ed/app/manufacturing_report.py:24), [app/intake.py:3786](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3786) | 2열·무번호·영양강화용도·냉동보관 원료, 누락 번호/총 행 수, 빈 파서 AI 호출, 실제 4개 제조보고서 |
| B3g | 원재료명/원재료명 및 함량/전성분/성분명/Ingredients/Komposisi/Bahan 머리글 뒤를 성분 진술로 처리한다. 콜론 없는 머리글도 영양표·카탈로그·안전 문맥 제외를 해제한다. | [app/preassess_context.py:21](/Users/dany/glhac-wt-preassess-ed/app/preassess_context.py:21) | 7종 머리글 뒤 Cholesterol/Cheese 유지 |
| B4 | BPJPH 만료일 없음의 expiry_unknown·필수 expiry_date 예외와 정보 메타를 preassess에 한정했다. | [app/cert_verify.py:64](/Users/dany/glhac-wt-preassess-ed/app/cert_verify.py:64), [app/intake.py:1376](/Users/dany/glhac-wt-preassess-ed/app/intake.py:1376) | OFF에서 1c99df6와 expiry_unknown 및 _missing_fields=[expiry_date] 동일, ON 예외 유지 |
| m1 | autofill 잠금과 case 잠금을 획득한 뒤 pending·request_id·요청 이벤트를 처리한다. durable intent 커밋 뒤 완료 전에 다시 잠그며 자동 완료는 즉시 메일 전달을 시도한다. 실패는 기존 실패 기록/재전송 흐름을 유지한다. | [app/routers/preassess_edition.py:1102](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:1102), [app/routers/preassess_edition.py:1137](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:1137) | 동일 클릭 ID 병렬 HTTP, 작업자와 완료 경합, 초안 1개, 즉시 전달 실패 후 재전송 성공 |
| m2 | 메일의 포장재 기원 확인 문구는 origin_missing 사유가 있는 확인 필요 행에만 출력한다. | [app/routers/preassess_edition.py:780](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:780) | 저위험 포장재 14종에 기원 요청 없음, 확인 필요 행에는 유지 |
| m3 | verify_extraction이 공용 company_name_pending()을 호출한다. | [app/intake.py:4180](/Users/dany/glhac-wt-preassess-ed/app/intake.py:4180) | 공용 placeholder 함수 대체 조건을 통한 비교 생략 검증 |
| m4 | MSDS 6절 누출을 포함한 한·영 1~16절 제목을 인식한다. | [app/preassess_context.py:1](/Users/dany/glhac-wt-preassess-ed/app/preassess_context.py:1) | 32개 제목, 5→6절 전환 후 Blood 제외 해제 |
| m5 | Pork-ID의 같은 행/근접 200자 내 음성을 읽고 다른 열·괄호·시험방법을 허용한다. Negative/Not detected/ND 등을 제거한 뒤 남는 Positive/Detected/양성 또는 불명확 신호가 있으면 음성으로 처리하지 않는다. | [app/intake.py:2856](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2856), [app/preassess_context.py:21](/Users/dany/glhac-wt-preassess-ed/app/preassess_context.py:21) | 5종 음성 × 4종 양성 조건, 줄바꿈 시험방법, negative_declarations 및 위험 유지 |

신규 회귀: [tests/test_preassess_round3_fix1.py:1](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round3_fix1.py:1). 기존 테스트의 “충돌 이름을 한 행으로 병합”, “게피르 원재료 제외”, “중복 사본 fail 무시”, “동률 만료일 중 가장 이른 날짜 채움”, “원문 없는 ND 재저장 pass” 기대값은 이번 지시에 맞게 수정했다. 기존 동시 제출 테스트도 브라우저가 사용하는 동일 request_id로 초안 1개를 검증한다.

**1c99df6 메인 OFF 대조 범위**

Git에서 기준 intake/cert_verify 모듈을 읽어 실행했다. BPJPH OFF의 만료일 미상·필수 필드 누락, 정상 Lead 0.1 ppm·에탄올 2.5%·Alcohol 1.5%·돼지 DNA 검출/불검출·일반 인증서 ISO 날짜를 대조했다. B1/B2의 의도된 개선은 시험용액 30,000ppm 오독 차단, ND의 Detection limit 보존, DD-Mon 날짜 복구, Issue/Expiry 표의 만료 열 복구다. Gemini의 “에탄올 2.5% (기준 0.5% 이하)”와 Alcohol 1.5%는 기준 버전의 실제 fail을 유지한다. 이 대조는 테스트에 명시된 사례에 대한 검증이다.

**실자료 재현 방법**

제공된 `/private/tmp/pe-round2/reproduce.py`를 수정 전과 최종 작업 트리에서 실행했다. 추가로 같은 재생 방식에 인증서·품목제조보고서 재파싱, 3개 언어 메일, 문서별 필드/근거 출력을 붙인 `/private/tmp/pe-round3-fix1/reproduce.py`를 `5589a17` 읽기용 스냅샷과 작업 트리에 각각 적용했다. 아래 주 표는 이 확장 재현의 같은 입력 전후 비교다.

원본 바이트·SHA-256·표 구조·PDF 텍스트/저장 OCR을 읽고 제공 운영 JSON의 실제 후보 표기와 이전 위험 후보를 재생했다. 모델을 새로 호출한 운영 전체 재처리 결과는 아니다. 만료 판단일은 2026-12-11로 고정했다. 격리 SQLite와 로컬 캐시를 사용했고 외부 메일·HTTP 서버를 사용하지 않았다. 제공 원본 127개 파일의 작업 전후 SHA-256이 전부 같다. 운영 JSON에 기록된 업로드 126건을 재생했다.

```bash
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/reproduce.py round3fix1-final
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round3-fix1/reproduce.py before
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round3-fix1/reproduce.py after
```

| 패키지 | 행/고유 이름 | low_risk | needs_confirmation | certificate_linked | 위험 hit | 문맥 제외 | actions | recommendation |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 질경이 수정 전 | 72/72 | 28 | 43 | 1 | 21 | 30 | 5 | supplement |
| 질경이 수정 후 | 77/77 | 17 | 60 | 0 | 21 | 29 | 5 | supplement |
| 아미라 수정 전 | 25/25 | 6 | 18 | 1 | 17 | 23 | 2 | supplement |
| 아미라 수정 후 | 28/28 | 6 | 22 | 0 | 17 | 16 | 2 | reject |

| 패키지 | product/packaging/processing_aid | 집계/업로드 문서 | 중복 문서 | 음성 선언 | 회사명 |
| --- | --- | --- | --- | --- | --- |
| 질경이 | 36/35/1 → 41/35/1 | 39/44 | 5 | 3 → 3 | 주식회사질경이 |
| 아미라 | 17/0/8 → 26/0/2 | 52/82 | 30 | 1 → 1 | 아미라 밀크 |

질경이의 위험 충돌 한영 표기를 분리하면서 5개 이름이 추가됐다. 포장재 부분 일치 안전 판정과 제조사 확인 없는 인증서 연결을 제한해 확인 필요가 늘었다. 아미라는 게피르를 원재료로 복구하고 식초/VINEGAR·유산균/MICROBIAL CULTURE를 보존했다. 본문 농약 성분명만으로 시설 약품으로 처리하던 6행은 product로 돌아왔다. 애매한 제조보고서 조각은 새 원재료로 확정하지 않고 미판독 근거에 남겼다.

제공 스크립트를 그대로 실행한 비교는 아래와 같다. 이 경로는 제조보고서의 새 성분 추출과 인증서 재파싱 전체를 추가하지 않으므로 위 확장 재현과 원재료 수·갱신 actions가 다르다.

| 기본 스크립트 | 행/고유 | low/확인/연결 | 위험/문맥 제외 | actions | recommendation |
| --- | --- | --- | --- | --- | --- |
| 질경이 전 | 72/72 | 28/43/1 | 21/30 | 5 | supplement |
| 질경이 후 | 77/77 | 17/60/0 | 21/29 | 5 | supplement |
| 아미라 전 | 17/17 | 3/13/1 | 18/22 | 2 | supplement |
| 아미라 후 | 20/20 | 3/17/0 | 18/15 | 2 | reject |

**위험 목록과 문맥 제외**

| 위험 이름 | 질경이 전→후 | 아미라 전→후 |
| --- | --- | --- |
| Allantoin | 1 → 1 | 0 → 0 |
| Bitter melon extract (Momordica charantia) | 0 → 0 | 1 → 1 |
| Chicken / poultry | 0 → 0 | 1 → 1 |
| Cleaning agent (non-food) | 2 → 2 | 0 → 0 |
| Collagen | 3 → 3 | 0 → 0 |
| Compound premix (composition unspecified) | 0 → 0 | 1 → 1 |
| Dog-derived material | 1 → 1 | 4 → 4 |
| Ethanol (industrial/synthetic) | 3 → 3 | 3 → 3 |
| Flavor/Fragrance | 2 → 2 | 0 → 0 |
| Glycerin/Glycerol | 1 → 1 | 1 → 1 |
| Honey / honey extract | 0 → 0 | 1 → 1 |
| Hyaluronic acid | 1 → 1 | 0 → 0 |
| Lactic acid bacteria ferment | 2 → 2 | 0 → 0 |
| Magnesium Stearate | 1 → 1 | 0 → 0 |
| Pork (swine) | 0 → 0 | 1 → 1 |
| Propolis | 1 → 1 | 0 → 0 |
| Slip agent (erucamide/oleamide) | 2 → 2 | 0 → 0 |
| Vinegar (cuka) | 0 → 0 | 3 → 3 |
| Yeast (ragi) | 1 → 1 | 1 → 1 |

| 문맥 제외 사유 | 질경이 전→후 | 아미라 전→후 |
| --- | --- | --- |
| business_registration_label | 1 → 1 | 1 → 1 |
| catalogue_product | 0 → 0 | 3 → 2 |
| certified_product | 16 → 16 | 2 → 2 |
| finished_product | 0 → 0 | 6 → 0 |
| form_instruction | 1 → 1 | 2 → 2 |
| msds_safety_section | 11 → 10 | 6 → 6 |
| nutrition_label | 0 → 0 | 2 → 2 |
| packaging_roll_stock | 1 → 1 | 0 → 0 |
| probability_label | 0 → 0 | 1 → 1 |

위험 hit의 최종 이름별 수는 두 패키지 모두 유지됐다. 문맥 제외 감소는 게피르 원재료 복구와 같은 문서 안의 동일 제외 근거 중복 제거다. Collagen·Magnesium Stearate·향료·효모 배지·식초/주정 신호는 유지된다. 원문에서 다시 확인되지 않는 기존 후보도 담당자 확인 목록에 남는다.

**측정값과 recommendation 변경 근거**

질경이에 30,000ppm 실측값이 저장되지 않는다. 아미라 `17-1 MSDS 자료.pdf`의 에탄올 95% 표기 7곳이 보존돼 해당 파라미터의 fail이 초안 reject로 반영된다. 수정 전에는 같은 줄 뒤 “기준” 때문에 이 값들이 review/None으로 지워졌다. 아래는 원문 근거다. 이 문장들은 MSDS 노출·독성 참고 문맥이므로 완제품의 실제 에탄올 함량을 확인한 것으로 해석하면 안 된다. 직원은 보존된 수치와 원문을 함께 확인해야 한다.

| 문서 | 항목/값/저장판정 | 원문 |
| --- | --- | --- |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | TWA - 1000ppm 1900mg/m3 (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | TWA 1000 ppm (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | LD50 6200 ㎎/㎏ Rat (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | LC50 20000 ppm 10 hr Rat (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | LC50 42 ㎎/ℓ 96 hr Oncorhynchus mykiss (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | EC50 2 ㎎/ℓ 48 hr Daphnia magna (에틸 알코올 95%기준) |
| 17-1 MSDS 자료.pdf | ethanol_pct / 95.0 / fail | BOD5/COD 0.57 (에틸 알코올 95%기준) |

새 원문 근거를 확인하지 못한 할랄 값은 위 실자료처럼 자동 fail로 올리지 않는다. 별도 합성 회귀에서 기존 2.5%·pork_dna=1을 review와 “원문 근거 미확인 / 기존 fail”로 보존하고 반복 재처리 후에도 담당자 근거에 표시되는 것을 검증했다.

**인증서 만료와 제조보고서**

| 패키지 | 인증서 | 번호 | 만료일 전→후 | 최종 근거 |
| --- | --- | --- | --- | --- |
| 질경이 | 2. OLIGO-HA 등 MUI 할랄 인증서.pdf | ID00410028587300925 | 없음 → 없음 | BPJPH 만료일 없음 정보 |
| 아미라 | 2 밀락골드_할랄인증서_20.07.26-28.09.26.pdf | PR-KH/QR260720144457 | 2026-09-28 → 2026-09-28 | CERT_EXPIRED |
| 아미라 | 4 유산균_할랄인증서.pdf | NL10510500430 | 2021-08-31 → 2021-08-31 | CERT_EXPIRED |

밀락골드는 원문 `Expiry Date: 28-Sep-2026`을 통해 2026-09-28을 유지했고 유산균 2021-08-31과 함께 CERT_EXPIRED 및 업체 갱신 요청에 남는다. BPJPH는 전용판에서 CERT_NO_EXPIRY_BPJPH 정보가 유지된다. AI_ERROR를 감추는 변경은 없으며 이 로컬 재생은 모델 미사용 모드여서 운영 AI 오류 자체를 재현하는 시험은 아니다.

| 제조보고서 | 유형 | 읽은 성분 | 미판독 근거 | composition_read | 초안 경고 |
| --- | --- | --- | --- | --- | --- |
| 1 우유_품목제조보고서.pdf | coa_msds | 1 | 16 | False | MANUFACTURING_COMPOSITION_UNREAD |
| 5 가공소금(시험성적서 품목제조보고서).pdf | coa_msds | 2 | 4 | False | MANUFACTURING_COMPOSITION_UNREAD |
| 6 사과식초(품목제조보고서 갑).pdf | coa_msds | 0 | 33 | False | MANUFACTURING_COMPOSITION_UNREAD |
| 8 게피르_품목제조보고서_게피르_아미라밀크.pdf | coa_msds | 5 | 3 | False | MANUFACTURING_COMPOSITION_UNREAD |

사과식초 앞면은 결정론 성분 0개여서 기존 AI 경로로 폴백했다. 이번 재생에서는 AI가 비활성화되어 기존 운영 후보와 미판독 경고를 유지한다. 나머지 보고서도 OCR 조각·누락 가능성이 있어 완독으로 표시하지 않는다. 각 unread_rows에 원문·행·사유가 남는다.

**업체 actions — 최종 한국어 원문**

묶음 action 수는 질경이 5개, 아미라 2개다. 묶음 안의 요청 이름은 증가했다. 자체 제품 게피르는 업체 인증서 요청에서 제외하고, 제조사/공급사를 확인할 수 없는 행은 다른 업체 인증서로 연결하지 않는다. 내부 위험 판정·reject는 업체 메일에 넣지 않는다.

**질경이**

- 공장등록증 서류를 올려 주세요.
- 판독 실패 파일 “JilGyungY 2Xi Innerbalance.jpg”을 읽을 수 있는 파일로 다시 올려 주세요.
- 판독 실패 파일 “JilGyungYi Innerbalance.jpg”을 읽을 수 있는 파일로 다시 올려 주세요.
- 다음 원재료의 공급사 할랄인증서를 올려 주세요: BIONEAT WS (닥터  코스텍 / 우성씨앤티), Butylene Glycol (DAICEL CORPORATION / 코인코리아), DERMA-CLERA (래디안 / 윤영무역), Dextrose monohydrate, DJ DIOL-6 300 (디제이씨 / 코인코리아), EDTA-2NA (SHIJIAZHUANG JACKCHEM CO., LTD / 에이스바이오팜), Hydrolyzed Collagen (네오캠코리아), JJ-Soluble Collagen(HX) (올바름디앤비 / 제이제이켐), Lactobacillus bulgaricus, Lespedeza Bicolor Bark Extract (㈜에스디알생명공학), Magnesium Stearate (PETER GREVEN / 대종사), Magnesium sulfate, Nopalea Cochenillifera Extract (헤리메이드), NuCel 751 MG extract, OLIGO-HA (현대바이오랜드), Orange oil, Brazil (C&A / 세림향료), Propolis Extract (서울프로폴리스), RonaCare Allantoin (MERCK / 리치케미칼), Sodium chloride (덕산약품공업), Soy peptone, 도둑놈의지팡이뿌리추출물 (㈜에스디알생명공학), 락토리얼 (Beta Bio), 레몬추출물 (㈜에스디알생명공학), 마그네슘스테아레이트 (PETER GREVEN / 대종사), 병풀추출물 (㈜에스디알생명공학), 보검선인장추출물 (㈜에스디알생명공학)), 수용성프로폴리스추출물 10 (서울프로폴리스), 싸리나무껍질추출물 (㈜에스디알생명공학), 알로에베라잎추출물 (㈜에스디알생명공학), 은행나무잎추출물 (㈜에스디알생명공학), 정제포도당 (삼양제넥스 / 대종사), 참당귀뿌리추출물 (㈜에스디알생명공학), 코치닐선인장추출물 (헤리메이드), 티트리잎추출물 (㈜에스디알생명공학), 페퍼민트잎추출물 (㈜에스디알생명공학), 하이드롤라이즈드 콜라겐 솔루션 (네오캠코리아), 합성 에탄을, 80% (Ethyl Alcohol, 80%)
- 다음 포장재의 공급사 원료 기원(동물성 미사용) 확인서를 업로드해 주세요: 1,3-Benzenedicarboxylic acid polymer with 1,4-benzenedicarboxylic acid and 1,2-ethanediol, 2X 이너벨런스 DRG paper, 3,6-비스[4-(1,1-디메틸에틸)페닐]-2,5-디-하이드로피로로[3,4-c]피롤-1,4-디온, 4-클로로-2-[5-하이드록시-3-메틸-1-(3-설포페닐)피라졸-4-일라조]-5-메틸벤젠 설포닉 산, 칼슘 솔트, Benzenesulfonic acid, 4-chloro-2-(2-(4,5-dihydro-3-methyl-5-oxo-1-(3-sulfophenyl)-1H-pyrazol-4-yl)diazenyl)-5-methyl-, calcium salt (1:1), BLACK 303T, BLUE 51, Calcium stearate, C.I. 색소 청색 29, Copolymers of ethylene glycol and isophthalic acid with terephthalic acid, Ethylene bis stearamide (EBS), Grid Lacquer, Medical Kraft Paper, PIGMENT, Poly(ethylene terephthalate-isophthalate), Polyethylene terephthalate - Polyethylene isophthalate film, Poly(vinylidene dichloride), PVC/PVDC 300/60, RED 122, Trimethylopropane-neopentyl glycol-1,6-hexanediol-phthalic Polyester Resin, Zinc stearate, 말레인 산, 클로로에틸렌과 아세트산 비닐과의 중합체

**아미라**

- 다음 할랄인증서의 유효기간이 지났습니다. 갱신된 인증서를 올려 주세요: 2 밀락골드_할랄인증서_20.07.26-28.09.26.pdf / PR-KH/QR260720144457, 4 유산균_할랄인증서.pdf / NL10510500430
- 다음 원재료의 공급사 할랄인증서를 올려 주세요: 1,2-벤즈아이소티아졸린-3-온, (2,6-dichloro-4-trifluoromethylphenyl)-4-trifluoromethylsulfinyl-1H-pyrazole-3-carbonitrile, Deltamethrin, Dinotefuran, Ethoxylated castor oil, Fipronil, Freeze-dried DVS, MICROBIAL CULTURE (CHR HANSEN MALATSIA SDN BHD / 주피터인터내셔널), VINEGAR (오뚜기), 가공소금 (성진염업사), 기타가공품 [유산균], 밀락골드 (PRITCHITTS / 에스에이글로벌), 설탕 (AUSTRALIAN CANE RAW SUGAR / 삼양사울산1공장), 식초 (오뚜기), 식품첨가물[소르빈산칼륨], 옥수수전분 (LEGENDAGRO INTERNATIONAL LLC), 원유 [국산(세균수 기준 1BA)], 유산균 (CHR HANSEN MALATSIA SDN BHD / 주피터인터내셔널), 유함유가공품[밀락골드], 재제소금 [천일염(호주산) 100%]

전후 actions 전문과 3개 언어 메일은 아래 산출물에서 대조할 수 있다. 저위험 포장재에는 기원 확인 요청 문구가 없고 needs_confirmation의 origin_missing 행에만 남는다.

**검증 로그·재현 산출물**

| 검증 | 결과 | 근거 |
| --- | --- | --- |
| 지정 관련 Python 13개 파일 | 1,141 passed | [final-tests.log](/private/tmp/pe-round3-fix1/final-tests.log) |
| 최종 B1·CoA·AI 회귀 3개 파일 | 323 passed (위 범위와 중복 포함) | [final-measurement-tests.log](/private/tmp/pe-round3-fix1/final-measurement-tests.log) |
| 신규 검수 회귀 | 128 passed (위 범위에 포함) | [fix1-tests.log](/private/tmp/pe-round3-fix1/fix1-tests.log) |
| 실제 SPA 렌더러/전송/재시도 | 170 passed | [frontend-tests.log](/private/tmp/pe-round3-fix1/frontend-tests.log) |
| 원본 127개 SHA-256 | 전부 동일 | [before](/private/tmp/pe-round3-fix1/source-sha256-before.json) / [after](/private/tmp/pe-round3-fix1/source-sha256-after.json) |

13개 파일 실행 후, 같은 줄의 여러 파라미터에 기준값이 섞이지 않도록 근거 범위를 한 줄 수정하고 회귀 1개를 추가했다. 최종 코드의 해당 3개 파일 323개와 신규 회귀 128개를 다시 통과했다. 표의 테스트 수는 중복 집계이므로 합산하지 않는다.

질경이: [전후 비교 전](/private/tmp/pe-round3-fix1/jil-before.json), [전후 비교 후](/private/tmp/pe-round3-fix1/jil-after.json), [문서 필드/근거](/private/tmp/pe-round3-fix1/jil-after-document-facts.json), [한국어 메일](/private/tmp/pe-round3-fix1/jil-after-mail-ko.txt), [영어 메일](/private/tmp/pe-round3-fix1/jil-after-mail-en.txt), [인니어 메일](/private/tmp/pe-round3-fix1/jil-after-mail-id.txt).

아미라: [전후 비교 전](/private/tmp/pe-round3-fix1/amira-before.json), [전후 비교 후](/private/tmp/pe-round3-fix1/amira-after.json), [문서 필드/근거](/private/tmp/pe-round3-fix1/amira-after-document-facts.json), [한국어 메일](/private/tmp/pe-round3-fix1/amira-after-mail-ko.txt), [영어 메일](/private/tmp/pe-round3-fix1/amira-after-mail-en.txt), [인니어 메일](/private/tmp/pe-round3-fix1/amira-after-mail-id.txt).

요약 JSON: [before-summary.json](/private/tmp/pe-round3-fix1/before-summary.json), [after-summary.json](/private/tmp/pe-round3-fix1/after-summary.json). 기본 스크립트 비교: [수정 전](/private/tmp/pe-round2/round3fix1-before-summary.json), [최종](/private/tmp/pe-round2/round3fix1-final-summary.json).

`git diff --check`를 통과했다. 테스트는 지정한 파서·CoA·인증·원재료·전용판·접수·i18n 파일만 실행했다. 실제 운영 문서 재파싱, 기존 DB/초안 갱신, 외부 메일 발송 및 커밋은 수행하지 않았다.

**추가 한정 수정 — MSDS 참고 농도와 제품 시험 결과 구분 (2026-12-11)**

이 절은 위 109~119행의 “아미라 MSDS 95% 7건 fail 저장 → reject” 결과를 갱신한다. 이번 비교의 수정 전은 이전 절의 수정 후와 같은 **기존 미커밋 작업 트리**다. 이전 수정의 B1~B4·m1~m5를 되돌리지 않았다.

7포트 CLI를 다시 호출했으나 Port 1이 API 키 누락 HTTP 401로 REJECT(`a3e4b98b`)했다. 파일 생성 없이 끝나 제공된 AGENTS.md의 fallback 예외로 수정했다. [파이프라인 로그](/private/tmp/pe-msds-context/pipeline.log).

- 공용 추출과 저장에 [measurement_context.py](/Users/dany/glhac-wt-preassess-ed/app/measurement_context.py)를 적용했다. MSDS/SDS/물질안전보건자료의 2·3·8·11·12절, TWA/STEL/LD50/LC50/EC50/BOD/COD/노출기준/독성 문장, processing_aid/facility 약품의 성분 농도는 제품 시험 측정행으로 저장하지 않는다. 파일명·본문·표시 용도를 사용하며, 혼합 PDF의 실제 CoA 결과는 따로 유지한다.
- 제외 후보는 문서 필드 `_measurement_context_exclusions` 및 담당자 화면의 기존 “문맥상 제외” 목록에 남는다. 파라미터·값·단위·원문·파일·사유를 보존하고 한/영/인니어 사유를 표시한다. 재처리 시 기존 자동 추출행도 같은 기준으로 이동하며 정상 측정행과 수동 입력행은 유지한다. 신청인 문서 응답에는 내부 제외 목록을 노출하지 않는다.
- 전용판에서 `ethanol_pct`/`pork_dna` fail로 reject하는 것은 제품·원료 시험성적서/CoA 출처가 확인되는 경우로 제한했다. 나머지는 supplement와 **“할랄 관련 수치 원문 확인 필요 · 파일 · 파라미터=값 · 원문”** 근거를 표시한다. 이미 등록된 원재료의 BLOCK에 의한 reject는 유지한다. 다른 문서의 미확인 95%가 실제 CoA 2.5% fail을 가리지 않는 것도 검증했다.
- B1은 유지된다. 정상 값, ND·상한·검출한계, 원문 미확인 값과 이전 fail 근거를 보존한다. `GLHAC_EDITION` OFF의 `1c99df6` 대조는 **제품 CoA 에탄올 2.5% fail 유지**, **MSDS 독성 문장의 95% 측정행 비저장 및 제외 목록 보존**을 명시적으로 확인한다. 이 제외는 전용판 토글과 무관한 공용 개선이다.

**동일 입력 재현 결과**

기존 확장 재현 스크립트를 [reproduce.py](/private/tmp/pe-msds-context/reproduce.py)로 복사하여 측정행 및 측정 후보 제외 목록을 출력하도록 보강했다. `HEAD + 작업 시작 시 미커밋 diff`로 만든 격리 스냅샷과 최종 작업 트리에 각각 적용했다. 기존과 동일하게 원본 바이트·저장 OCR·운영 후보를 재생하며, 모델을 새로 호출하는 운영 전체 재처리는 아니다. 업로드 126건을 재생했고 원본 127개 파일의 SHA-256은 모두 동일하다. 격리 SQLite를 사용했으며 외부 메일 발송은 없다.

```bash
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-msds-context/reproduce.py before
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-msds-context/reproduce.py after
```

| 패키지 | recommendation 전→후 | 저장 측정행 전→후 | 저장 fail 전→후 | 문맥 제외 전체 전→후 | 그중 측정 후보 제외 전→후 |
| --- | --- | --- | --- | --- | --- |
| 질경이 | supplement → supplement | 10 → 8 | 0 → 0 | 29 → 31 | 0 → 2 |
| 아미라 | reject → supplement | 10 → 3 | 7 → 0 | 16 → 23 | 0 → 7 |

아미라의 `17-1 MSDS 자료.pdf`에 있던 `ethanol_pct=95` 7건은 저장 측정행에서 0건이 됐다. 위 표에 인용한 TWA 2문장·LD50·LC50 2문장·EC50·BOD5/COD 문장은 각각 `value=95`, 파일명, 원문, **“MSDS 독성/노출 문맥”** 사유와 함께 제외 목록에 남는다. 나머지 측정행은 `pork_dna=0/pass` 1건과 `arsenic_ppm=None/review` 2건으로 유지됐다. 제외 근거 7건에 대응하는 할랄 수치 원문 확인 근거도 초안에 표시된다.

질경이에서 이동한 2건은 `1차 포장(제품)_실린지(염료, MI-5562)_MSDS.pdf`의 TWA 문맥 `lead_ppm`·`arsenic_ppm` 후보다. 기존 값은 모두 `None/review`였고 실제 정량 시험 결과가 아니었다. `0.05mg/m3`, `0.012mg/m3`가 적힌 원문은 그대로 남기며 이를 제품 함량 ppm으로 환산하지 않는다. 나머지 8개 review 행은 유지되고 30,000ppm 실측값도 저장되지 않는다.

두 패키지의 원재료 행·등급·그룹·위험 hit·음성 선언·회사명·문서 및 중복 집계·업체 actions는 이번 수정 전후 동일하다. 위험 hit는 질경이 21/아미라 17, 업체 actions는 5/2다.

재현 산출물: [전 요약](/private/tmp/pe-msds-context/before-summary.json), [후 요약](/private/tmp/pe-msds-context/after-summary.json), [질경이 최종](/private/tmp/pe-msds-context/jil-after.json), [아미라 최종](/private/tmp/pe-msds-context/amira-after.json), [질경이 문서 근거](/private/tmp/pe-msds-context/jil-after-document-facts.json), [아미라 문서 근거](/private/tmp/pe-msds-context/amira-after-document-facts.json), [원본 해시 전](/private/tmp/pe-msds-context/before-source-sha256.json), [원본 해시 후](/private/tmp/pe-msds-context/after-source-sha256.json).

**이번 한정 검증**

| 검증 | 결과 | 로그 |
| --- | --- | --- |
| MSDS 문맥·B1·출처 판정·중복·BLOCK·메인 OFF 대조 관련 선택 실행 | 142 passed | [targeted-tests.log](/private/tmp/pe-msds-context/targeted-tests.log) |
| 기존 정량 추출·구간·결과 열·DNA·반복 저장 선택 실행 | 103 passed | [quant-tests.log](/private/tmp/pe-msds-context/quant-tests.log) |
| 기존 담당자 제외 목록 및 한/영/인니어 MSDS 수치 표시 | 4 passed | [ui-tests.log](/private/tmp/pe-msds-context/ui-tests.log) |

```bash
/Users/dany/glhac-wt-bizparse/.venv/bin/python -m pytest -q tests/test_preassess_round3_fix1.py tests/test_preassess_round2.py -k 'msds_context or b1 or b3c or b3e or 02 or 09'
/Users/dany/glhac-wt-bizparse/.venv/bin/python -m pytest -q tests/test_ai_r3_intake.py -k 'quantitative or interval or metadata or result or reprocessing or analytes or dna'
node --test --test-name-pattern='contextual exclusion|excluded MSDS|dictionary|translation' tests/preassess_edition.test.cjs
```

이번 관련 테스트는 합계 249개이며 위 이전 작업의 테스트 수와 합산하지 않는다. 원래 `coa_msds` 유형이나 출처 불명의 fail만으로 reject를 기대하던 관련 테스트는 실제 CoA 출처를 명시하거나 supplement 기대값으로 갱신했다. 기존 파서가 판독하지 못한 DNA 행은 새로 양성으로 단정하지 않고 원문을 제외 근거에 유지한다. 전체 CI, 운영 DB 갱신, 배포, Git 커밋은 실행하지 않았다.
