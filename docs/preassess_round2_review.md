**실서버 실서류 2차 결함 수정 보고 — 2026-12-11**

작업 위치: `/Users/dany/glhac-wt-preassess-ed`, 브랜치 `feat/preassess-edition`, HEAD `af7c61b`. 커밋·배포·실제 메일 발송 없이 작업 트리만 수정했다. 외부 업체 원본은 데이터로만 읽었고 실행·임포트하거나 저장소에 복사하지 않았다. 전체 CI와 `run_ci_local.sh`는 실행하지 않았다.

사용자 AGENTS 지침에 따라 cli-v2 파이프라인을 먼저 호출했으나 Port 1에서 API 키 누락 HTTP 401로 REJECT되었다. 지침의 “cli-v2가 실패했을 때 fallback” 예외로 직접 수정했다.

공용 변경은 2a의 측정값 근거 검사와 7의 명백한 문자열 오탐(사업자등록증 개업일 라벨, roll stock, Probability)에 한정했다. 제출·회사명·원재료 표시·그룹·포장재·문서별 제외·PORK-ID·합본 양식·해시 중복 처리는 전용판 경로 또는 `GLHAC_EDITION=preassess` 조건 안에 있다.

**항목별 원인과 수정**

**1. 세션 만료와 접수 유실.** 기존 프런트는 분석 완료를 기다린 뒤 제출 POST를 보내므로 30분 토큰보다 분석이 길면 서버에 신청 의도가 남지 않았다. 파일 전송 완료 후 분석을 기다리지 않고 POST하여 `pe.submit_requested`를 먼저 커밋한다. 이후 자동 파싱 완료·verify 완료 훅과 기동 복구가 동일한 제출 서비스로 초안·담당자 배정·접수점검 메일 큐를 생성하고 `pe.submit_completed`를 같은 트랜잭션에 기록한다. 이미 분석이 끝난 경우 즉시 처리한다. 자동 완료는 업체 토큰을 요구하지 않는다. 같은 `request_id` 재시도와 대기 중 중복 요청은 한 번 처리하며, 기존 보완 재신청·메일 재시도·최종 확정 가드는 유지한다. 프런트는 “분석이 끝나면 자동으로 접수됩니다(창을 닫아도 됨)”를 표시하고, 요청 저장 직후 상세 조회가 401이어도 성공 안내를 유지한다. 업로드 실패가 남은 경우의 기존 제출 차단은 유지했다.

[app/routers/preassess_edition.py:971](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:971), [app/routers/preassess_edition.py:1005](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:1005), [app/routers/preassess_edition.py:1053](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:1053), [app/routers/preassess_edition.py:257](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:257), [app/main.py:8359](/Users/dany/glhac-wt-preassess-ed/app/main.py:8359), [app/main.py:8556](/Users/dany/glhac-wt-preassess-ed/app/main.py:8556), [app/static/preassess/app.js:568](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/app.js:568), [tests/test_preassess_round2.py:60](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:60)

**2. 30,000ppm 오독과 reject.** `Declaration of Compliance Pharma and Food.pdf` 8쪽의 중금속 시험 표를 직접 렌더링하여 확인했다. Arsenic/Cadmium/Lead/Mercury 다음 줄에 있는 시험용액 `3 % Acetic acid`를 결과로 읽고 `3 × 10,000 = 30,000ppm`으로 환산한 것이 원인이다. 원문에는 ND와 검출한계가 있고, 앞부분의 합산 중금속 100ppm 문구도 규제 한도다. 규제 한도·시험용액·제품명 농도는 수치 결과 대신 review로 남긴다. 원문 근거 문자열과 독립 재추출 값이 일치하는지 저장 직전에 검사하며 검출한계·구간 숫자도 검사하며, 근거 없는 값은 측정값 테이블과 문서 추출 JSON 모두에서 null/review로 정리한다. 원문 줄바꿈(CRLF 포함)을 보존한다. 이 네 항목은 재생에서 모두 30,000/fail → null/review가 되었다. 전용판 reject는 차단 원재료 또는 ethanol_pct/pork_dna fail로 제한한다. 다른 측정값의 fail/review에는 펼쳐진 원재료 섹션 ground로 “할랄 외 측정값 원문 확인 필요 · 파일명 · 항목”을 표시한다. 수동 측정값은 그대로 유지한다.

[app/intake.py:2492](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2492), [app/intake.py:2839](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2839), [app/main.py:6941](/Users/dany/glhac-wt-preassess-ed/app/main.py:6941), [app/routers/preassess_edition.py:442](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:442), [tests/test_preassess_round2.py:114](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:114), [tests/test_preassess_round2.py:160](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:160)

**3. 아미라 회사명.** 분류 단계는 파일명을 함께 사용하여 `rule_type=nib_business_license`를 얻었지만, 소유권 자동 반영은 파일명을 비운 `refine_doctype_reason("", None, text)`로 재확인했다. 질경이는 독립된 사업자등록증 제목 줄이 있었고, 아미라 OCR은 `국세청 사 업자 등 록증 (일반과세자)`가 한 줄에 있어 엄격한 제목 규칙을 통과하지 못했다. 따라서 아미라만 `unconfirmed_document_type`으로 보류되었다. 전용판에서 규칙 분류가 사업자등록증이고 verify가 ok/warn이며 명시적 유형 오류가 없으면 이를 인정한다. 실제 사업자번호·다른 업체·원문 밖 값 충돌 가드는 유지한다. 케이스 생성 기본값 `My Company`/빈 값은 회사명 비교·소유권·verify 불일치의 기준에서 제외한다. 회사명·사업자번호·대표자·주소 반영을 합성 테스트로 검증했다. 이름에 Test/Demo가 들어간 실제 업체명을 임의로 placeholder 취급하지 않는다.

[app/main.py:7618](/Users/dany/glhac-wt-preassess-ed/app/main.py:7618), [app/main.py:2068](/Users/dany/glhac-wt-preassess-ed/app/main.py:2068), [app/main.py:8486](/Users/dany/glhac-wt-preassess-ed/app/main.py:8486), [app/intake.py:3861](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3861), [tests/test_preassess_round2.py:171](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:171)

**4. 같은 이름의 중복 행.** 기존 표시 키가 `(정규화 이름, 문서/시트/행)`이어서 Form.4·Form.5 및 다른 문서의 동일 원재료가 여러 행이 되었다. 정규화된 동일 정체성은 한 행으로 합치고 모든 원본 표기와 파일·시트·행을 sources에 보존한다. 알려진 서로 다른 물질을 같은 행에 잘못 병기한 경우(예: 정제수/Lard)는 기존 동의어 사슬 방지 규칙으로 분리해 검토를 유지한다. 업체 material_evidence와 메일의 이름도 중복 제거한다. 질경이 102/고유72 → 72/고유72, 아미라 36/고유18 → 17/고유17(게피르 1개 정체성은 10번의 검토 목록으로 이동).

[app/preassess_materials.py:199](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:199), [app/preassess_materials.py:345](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:345), [app/routers/preassess_edition.py:580](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:580), [app/routers/preassess_edition.py:650](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:650), [tests/test_preassess_round2.py:189](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:189)

**5. 시설 약품 그룹.** 이름이 일반적인 MSDS에서는 용도 근거가 부족해 기본 product 그룹으로 떨어졌다. 방역·살충제 용도/성분(Fipronil, Deltamethrin, Dinotefuran 등), Latex·락스·퐁퐁 등 자료의 문맥을 사용해 processing_aid로 분류한다. 재생에서 아미라 시설 약품 8행이 이 그룹으로 이동했다. 업체 할랄인증서 요청에서 제외하고 담당자 확인 상태를 남긴다.

[app/preassess_materials.py:51](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:51), [app/routers/preassess_edition.py:580](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:580), [tests/test_preassess_round2.py:203](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:203)

**6. 포장재.** 합성고분자·명시된 무기 안료/충전제·종이·알루미늄·MEK/초산에틸을 포장재 문맥에서 low_risk로 분류한다. 동물 유래 가능 원료 규칙을 먼저 적용하여 stearate, EBS/erucamide/oleamide, glycerol ester, 우지·라놀린·카제인, 불명 혼합물 등의 확인을 유지한다. 질경이 포장재 35행 중 low_risk 3→24, 확인 필요 32→11. 남은 요청은 “공급사 원료 기원(동물성 미사용) 확인서”이며 할랄인증서가 아니다. 조성이 명확하지 않은 색소 상품명까지 일괄 안전 처리하지 않았다.

[app/preassess_materials.py:99](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:99), [app/routers/preassess_edition.py:580](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:580), [app/routers/preassess_edition.py:650](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:650), [tests/test_preassess_round2.py:212](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:212)

**7. 위험 키워드 문맥.** Probability의 소문자 문자열에 인도네시아어 돼지 별칭 `babi`가 포함되어 부분 일치로 Pork가 검출되었다. 공백이 임의로 들어간 개업연월일 라벨과 roll stock도 원료 별칭으로 오인되었다. 이 세 표현은 공용 스크리닝에서 정확한 문구만 마스킹하고 원문 문장을 보존한다. 전용판은 MSDS 4·5·8·11·12절 및 지정 응급/소화 문구, 영양성분표 콜레스테롤, 카탈로그 제품명 Cheese, 인증서 제품 목록을 별도 문맥으로 판정한다. 구성성분·생산 사용 진술과 카탈로그 실제 성분 목록은 위험 검토를 유지한다. 인증 대상 제품명은 기존 인증서 연결 근거로 사용하고 위험 제외 이유를 남긴다. PORK-ID에서 명시적 음성/불검출은 negative_declarations로, 미판독/양성은 확인 대상으로 남긴다. 원문이 없거나 잘린 이전 위험 후보는 확인 목록에서 지우지 않는다. 문맥 제외 목록에는 문장·파일·사유가 있고 담당자 화면에서 볼 수 있다.

[app/screening.py:706](/Users/dany/glhac-wt-preassess-ed/app/screening.py:706), [app/preassess_context.py:18](/Users/dany/glhac-wt-preassess-ed/app/preassess_context.py:18), [app/preassess_materials.py:126](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:126), [app/preassess_materials.py:189](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:189), [app/intake.py:2748](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2748), [app/static/preassess/app.js:634](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/app.js:634), [tests/test_preassess_round2.py:226](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:226)

**8. 합본 제품 목록.** 기존 필수서류 검사는 주 문서 유형만 확인했다. Form.4 행렬의 제품 열과 재료 행을 따로 파싱하고 실제 제품이 있는 Form.3/Form.4를 product_list 보조 유형으로 인정한다. 질경이의 제품 목록 요청이 사라졌다. 원본 Form.4 12행 C열의 `BIONEAT WS`는 제품 열이 아니라 실제 재료명이다. 제품명은 오른쪽 열의 9행에 있어 BIONEAT WS는 삭제하지 않았다.

[app/intake.py:1729](/Users/dany/glhac-wt-preassess-ed/app/intake.py:1729), [app/routers/preassess_edition.py:552](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:552), [app/routers/preassess_edition.py:580](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:580), [tests/test_preassess_round2.py:271](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:271)

**9. 같은 내용 파일.** 동일 케이스의 SHA-256 file_hash가 같은 문서를 대표 1건으로 묶는다. 모든 업로드는 화면에 유지하되 나머지는 “중복 파일”과 duplicate_of로 표시한다. 초안 문서 수, 위험·원재료 출처, 측정값 및 초안 변경 감지는 대표 문서만 사용한다. 빈 해시는 서로 다른 파일로 취급한다. 질경이 44개 중 5개 중복(집계39), 아미라 82개 중 30개 중복(집계52). 원본 파일이나 DB 문서를 삭제하지 않는다.

[app/routers/preassess_edition.py:307](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:307), [app/routers/preassess_edition.py:320](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:320), [app/routers/preassess_edition.py:552](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:552), [app/static/preassess/app.js:309](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/app.js:309), [tests/test_preassess_round2.py:285](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:285)

**10. 우유와 게피르.** 제공된 운영 admin_view.json에는 우유가 실제로 3행(Form.4, Form.5, Material list)에 있었다. 따라서 이 자료로 “원재료 행에서 완전 누락”은 재현되지 않았다. 원본 Form.5 7행은 C/D열 우유/MILK, E열 `국산원유(우유100%)`이다. E열은 재료 유형/설명이며 별도 원재료명이 아니다. 이제 우유 1행에 3개 파일/시트 위치(한영 표기 기준 sources 6개)와 해당 설명·제조사 정보를 보존하여 담당자에게 보인다. 게피르는 Form.3/4의 완제품이면서 Form.5 14행에도 기재된 원본 자체의 중복 역할 문제다. 제품/재료 충돌 후보와 “문맥상 제외” 근거에 남기고 일반 원재료 및 업체 인증서 요청에서는 뺐다. 단순 삭제나 임의 새 원료 생성은 하지 않았다.

[app/intake.py:1729](/Users/dany/glhac-wt-preassess-ed/app/intake.py:1729), [app/preassess_materials.py:326](/Users/dany/glhac-wt-preassess-ed/app/preassess_materials.py:326), [app/static/preassess/app.js:615](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/app.js:615), [tests/test_preassess_round2.py:271](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round2.py:271)

**재현 방법과 수치의 범위**

로컬 재현 스크립트는 [reproduce.py](/private/tmp/pe-round2/reproduce.py)이다. `tests/`와 scratchpad 밖 `/private/tmp/pe-round2/`에 두었다. before는 HEAD af7c61b의 신뢰된 저장소 코드 스냅샷, after는 현재 작업 트리를 사용한다. 원본 파일 해시·XLSX 구조·PDF 텍스트/페이지 OCR·이미지 OCR을 읽고, 운영 JSON의 원재료 후보 표기와 이전 위험 후보를 재생했다. AI를 다시 호출한 운영 파이프라인 전체 재실행은 아니다. 격리 SQLite DB를 사용하며 네트워크·메일·HTTP 서버를 사용하지 않는다.

아미라 등록증은 원본 이미지를 눈으로 대조한 텍스트와 사용자가 제공한 운영 company_name 필드를 이용해 OCR 줄 배치/분류 충돌을 재생했다. 로컬 Tesseract와 운영 OCR의 결과는 다르다. 특히 아미라 MSDS의 제품명 “에탄올 95%”를 이전 코드가 측정값으로 읽어 로컬 before는 reject지만 제공된 운영 권고는 supplement다. 질경이 제품 사진 2개는 로컬 OCR이 빈 값을 반환하여 before/after에 동일한 재업로드 요청이 추가된다. 운영 결과와 통제 재생 결과를 아래에서 구분했다.

```bash
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/reproduce.py before
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round2/reproduce.py after
```

| 패키지/구분 | 행/고유 | low_risk | needs_confirmation | certificate_linked | 위험 목록 건수 | actions | recommendation | 회사명 |
|---|---:|---:|---:|---:|---:|---:|---|---|

| 질경이 제공 운영 | 102/72 | 10 | 90 | 2 | 29 | 3 | reject | 주식회사질경이 |
| 질경이 로컬 before | 102/72 | 10 | 90 | 2 | 31 | 5 | reject | 주식회사질경이 |
| 질경이 로컬 after | 72/72 | 28 | 43 | 1 | 21 | 5 | supplement | 주식회사질경이 |
| 아미라 제공 운영 | 36/18 | 8 | 28 | 0 | 26 | 1 | supplement | 미반영(null) |
| 아미라 로컬 before | 36/18 | 8 | 28 | 0 | 36 | 1 | reject | My Company |
| 아미라 로컬 after | 17/17 | 3 | 14 | 0 | 18 | 1 | supplement | 아미라 밀크 |


위험 건수는 문서별 표시 항목 수다. 동명의 실제 위험이 서로 다른 자료에 있으면 유지된다. 문맥상 제외는 별도 집계하며, 자료가 부족한 이전 위험 후보도 위험 목록에 남는다.

| 로컬 집계 | 질경이 before→after | 아미라 before→after |
|---|---|---|
| product / packaging / processing_aid | 66/35/1 → 36/35/1 | 36/0/0 → 9/0/8 |
| 집계 문서 / 업로드 문서 | 44/44 → 39/44 | 82/82 → 52/82 |
| 문맥상 제외 | 0 → 30 | 0 → 22 |
| negative_declarations | 3 → 3 | 0 → 1 |

**위험 키워드 목록 — 통제 재생 before→after**

| 이름 | 질경이 | 아미라 |
|---|---:|---:|

| Alcoholic beverage | 1 → 0 | 1 → 0 |
| Allantoin | 1 → 1 | 0 → 0 |
| Bitter melon extract (Momordica charantia) | 0 → 0 | 2 → 1 |
| Blood | 2 → 0 | 0 → 0 |
| Blood plasma / hemoglobin | 1 → 0 | 1 → 0 |
| Broth / stock (kaldu) | 2 → 0 | 0 → 0 |
| Cheese | 0 → 0 | 1 → 0 |
| Chicken / poultry | 0 → 0 | 1 → 1 |
| Chocolate (milk/white/compound) | 0 → 0 | 2 → 0 |
| Cholesterol | 0 → 0 | 2 → 0 |
| Cleaning agent (non-food) | 2 → 2 | 2 → 0 |
| Collagen | 3 → 3 | 0 → 0 |
| Compound premix (composition unspecified) | 0 → 0 | 1 → 1 |
| Dog-derived material | 2 → 1 | 9 → 5 |
| Ethanol (industrial/synthetic) | 5 → 3 | 4 → 3 |
| Flavor/Fragrance | 2 → 2 | 0 → 0 |
| Glycerin/Glycerol | 1 → 1 | 1 → 1 |
| Honey / honey extract | 0 → 0 | 2 → 1 |
| Hyaluronic acid | 2 → 1 | 0 → 0 |
| Lactic acid bacteria ferment | 2 → 2 | 0 → 0 |
| Magnesium Stearate | 1 → 1 | 0 → 0 |
| Pork (swine) | 0 → 0 | 2 → 1 |
| Propolis | 1 → 1 | 0 → 0 |
| Slip agent (erucamide/oleamide) | 2 → 2 | 0 → 0 |
| Vinegar (cuka) | 0 → 0 | 3 → 3 |
| Yeast (ragi) | 1 → 1 | 2 → 1 |


콜라겐·마그네슘스테아레이트·향료·효모 배지·식초 주정 및 조성 불명 신호를 유지했다. 잔존 Dog-derived에는 OCR의 독립된 “개”, MSDS 사용 제한의 동물 언급 등이 있다. 이 작업에서 근거 없이 전부 숨기지 않았다. 원문 미확보 이전 후보(Honey/Yeast 등)도 확인 필요로 남는다. 전체 파일명·근거 문장은 아래 JSON에 있다.

| 문맥상 제외 사유 | 질경이 | 아미라 |
|---|---:|---:|

| business_registration_label | 1 | 1 |
| catalogue_product | 0 | 3 |
| certified_product | 16 | 2 |
| finished_product | 0 | 6 |
| form_instruction | 1 | 2 |
| msds_safety_section | 11 | 6 |
| nutrition_label | 0 | 1 |
| packaging_roll_stock | 1 | 0 |
| probability_label | 0 | 1 |


**업체 actions와 메일**

질경이: 운영 actions 3건은 공장등록증·제품 목록·원재료 인증서 묶음이다. 통제 재생에서는 before/after 모두 사진 OCR 공백 2건이 더 있다. 제품 목록 요청 1건을 제거하고 원재료 증빙을 제품 인증서 1건과 포장재 기원 확인서 1건으로 분리했으므로 로컬 action 객체 수는 5→5다. 이는 중복 이름이 남았다는 뜻이 아니다. 아미라는 1→1개의 제품 원료 증빙 묶음이며, 시설 약품·게피르·중복 원료명은 그 본문에서 빠졌다. 메일은 같은 intake_check를 사용한다.

**질경이 after actions 전체**

- 공장등록증 서류를 올려 주세요.
- 판독 실패 파일 “JilGyungY 2Xi Innerbalance.jpg”을 읽을 수 있는 파일로 다시 올려 주세요.
- 판독 실패 파일 “JilGyungYi Innerbalance.jpg”을 읽을 수 있는 파일로 다시 올려 주세요.
- 다음 원재료의 공급사 할랄인증서를 올려 주세요: BIONEAT WS, Butylene Glycol, DERMA-CLERA, Dextrose monohydrate, DJ DIOL-6 300, EDTA-2NA, JJ-Soluble Collagen(HX), Lactobacillus bulgaricus, Magnesium sulfate, NuCel 751 MG extract, Orange oil, Brazil, RonaCare Allantoin, Sodium chloride, Soy peptone, 도둑놈의지팡이뿌리추출물, 락토리얼, 레몬추출물, 마그네슘스테아레이트, 병풀추출물, 보검선인장추출물, 수용성프로폴리스추출물 10, 싸리나무껍질추출물, 알로에베라잎추출물, 은행나무잎추출물, 정제포도당, 참당귀뿌리추출물, 코치닐선인장추출물, 티트리잎추출물, 페퍼민트잎추출물, 하이드롤라이즈드 콜라겐 솔루션, 합성 에탄을, 80% (Ethyl Alcohol, 80%)
- 다음 포장재의 공급사 원료 기원(동물성 미사용) 확인서를 업로드해 주세요: 3,6-비스[4-(1,1-디메틸에틸)페닐]-2,5-디-하이드로피로로[3,4-c]피롤-1,4-디온, 4-클로로-2-[5-하이드록시-3-메틸-1-(3-설포페닐)피라졸-4-일라조]-5-메틸벤젠 설포닉 산, 칼슘 솔트, BLACK 303T, BLUE 51, Calcium stearate, C.I. 색소 청색 29, Ethylene bis stearamide (EBS), Grid Lacquer, PIGMENT, RED 122, Zinc stearate

**아미라 after actions 전체**

- 다음 원재료의 공급사 할랄인증서를 올려 주세요: Freeze-dried DVS, 가공소금, 설탕, 식초, 옥수수전분


각 before/after action 원문과 모든 위험·출처 데이터: [before-summary.json](/private/tmp/pe-round2/before-summary.json), [after-summary.json](/private/tmp/pe-round2/after-summary.json), [jil-before.json](/private/tmp/pe-round2/jil-before.json), [jil-after.json](/private/tmp/pe-round2/jil-after.json), [amira-before.json](/private/tmp/pe-round2/amira-before.json), [amira-after.json](/private/tmp/pe-round2/amira-after.json).

**검증**

최종 측정값 저장 보강 후 신규 회귀·CoA·기존 측정 경계 테스트 468개 통과: [measurement-final-tests.log](/private/tmp/pe-round2/measurement-final-tests.log).

관련 검사만 실행했다. 아래 묶음은 일부 테스트가 겹치므로 합산한 고유 테스트 수로 표현하지 않는다.

| 검사 | 결과 | 로그 |
|---|---|---|
| 신규 10개 항목 합성 회귀(매개변수 포함), 1c99df6 OFF 대조 포함 | 76 passed | [round2-final-tests.log](/private/tmp/pe-round2/round2-final-tests.log) |
| 원재료 정확도·이전 검수·CoA·소유권·자동 파싱 복구·스크리닝 | 1,300 passed | [targeted-tests.log](/private/tmp/pe-round2/targeted-tests.log) |
| 신규 회귀·기존 측정/CoA 경계·Form 표 파싱 | 426 passed | [shared-tests.log](/private/tmp/pe-round2/shared-tests.log) |
| 최종 제출/접수/초안/등록/검토/확정/기동 선택 회귀 | 245 passed, 280 deselected | [edition-final-tests.log](/private/tmp/pe-round2/edition-final-tests.log) |
| 실제 SPA 렌더러·전송·재시도·문맥 목록·중복 표시 | 170 passed | [frontend-tests.log](/private/tmp/pe-round2/frontend-tests.log) |

`1c99df6`의 intake/screening 코드를 Git에서 읽어 OFF 상태에서 정상 측정값과 실제 위험 신호가 유지됨을 대조했다. 잘못된 시험용액 30,000ppm 및 개업일/Probability 오탐은 의도대로 달라짐을 확인했다. PORK-ID 새 인식은 전용판에서만 켜진다. 신규 회귀는 외부 원본 없이 합성 XLSX/문장/격리 DB로 수행한다. 기존 동의어 사슬 방지, 진짜 업체/번호 충돌, 확정 후 차단, 보완 재신청과 메일 재시도 테스트를 유지했다.

모든 변경은 작업 트리에 남아 있다. 실서버 기존 문서 재파싱·이미 저장된 초안 갱신·실서버 배포는 수행하지 않았다. 기존의 잘못 저장된 측정값을 일괄 삭제하는 데이터 마이그레이션도 하지 않았다. 새 파싱에는 원문 검사, 새 초안에는 할랄 외 fail의 supplement 및 가시적 근거가 적용된다.
