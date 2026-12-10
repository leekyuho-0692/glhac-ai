**실서버 실서류 3차 결함 수정 보고 — 2026-12-11**

작업 위치는 `/Users/dany/glhac-wt-preassess-ed`, 브랜치는 `feat/preassess-edition`, 기준 HEAD는 `d6b05e7`이다. 요청한 4건을 작업 트리에서 수정했다. 커밋·배포·운영 DB 변경·실제 메일 발송·전체 CI는 하지 않았다. 제공된 jil/amira 원본은 읽기 전용으로 취급했다.

사용자 AGENTS 지침대로 cli-v2를 호출했다. trace `62da53e0`에서 Port 1이 API 키 누락 HTTP 401로 REJECT하여, 명시된 실패 시 fallback 예외로 직접 수정했다. 이 401은 **로컬 개발 파이프라인 오류이며 운영 문서의 AI_ERROR 원인이라는 뜻이 아니다.**

**수정 범위와 원인**

1. **할랄인증서 만료일 보조 추출.** 기존 결정론 추출은 숫자 날짜만 인식했고, `_parsed_result`는 `_field_meta`가 있으면 결정론 필드를 합치지 않았다. 따라서 AI가 빈 만료일을 반환하거나 원문에 없는 날짜가 거절된 뒤에도 `28-Sep-2026`을 복구하지 못했다. 할랄인증서에 한해 라벨에 붙은 날짜를 읽고, 빈 값 또는 원문에서 확인되지 않는 값을 보충한다. 날짜 근거 확인은 AI 추출·fallback·재검증에서도 같은 유형 범위로 적용한다. 품질인증서와 다른 유형의 날짜 검증은 기존 동작을 유지한다.

   지원 라벨은 Expiry Date/Date of expiry/Expiration/Valid until·to·through/Validity period/Berlaku sampai·hingga/유효기간/만료일이며, DD-Mon-YYYY, DD/MM/YYYY, YYYY-MM-DD, 한국어 년월일, 영어·인도네시아어 월 이름을 처리한다. 라벨 바로 뒤 날짜만 읽어 같은 줄의 발급일·주기 시작일로 넘어가지 않는다. 명시적 기간 범위는 종료일을 사용한다. 서로 다른 만료 라벨 값이 충돌하면 보조 추출은 이른 날짜와 전체 후보를 남겨 검토 대상으로 표시한다. 이미 원문에서 확인되는 AI 값은 보존한다.

   채운 값은 `_field_meta`에 원문 문자열, `checks.in_source=true`, 추출 출처를 저장한다. 교체 전 값·메타데이터도 `previous`로 보존하고 `_missing_fields`를 다시 계산한다. HFA 본문 약어도 fallback에서 인식한다. 밀락골드 원문의 `Expiry Date: 28-Sep-2026`은 `2026-09-28`로 추출되어 기준일 `2026-12-11`에 `CERT_EXPIRED`가 된다. 유산균 인증번호의 OCR 공백 `NL105 10500430`도 완전한 라벨 값에서만 결합해 `NL10510500430`을 보존한다.

   코드: [인증서 보조 추출](/Users/dany/glhac-wt-preassess-ed/app/intake.py:2996), [공통 반환 경로](/Users/dany/glhac-wt-preassess-ed/app/intake.py:1376).

2. **업체 접수점검과 메일의 갱신 요청.** 전용판 접수점검은 읽기 실패·필수서류·원재료 증빙만 요청하고, 담당자 초안의 만료 사유는 소비하지 않았다. 이제 원문/인증서 필드의 만료·무효 사실을 별도로 읽어 `certificate_renewal` action을 만든다. 중복 파일은 기존 SHA-256 대표 문서로 한 번만 집계한다. 무효 표시 때문에 `other`로 분류된 할랄인증서도 처리한다.

   한국어 만료 요청은 “다음 할랄인증서의 유효기간이 지났습니다. 갱신된 인증서를 올려 주세요: <파일명 / 인증번호>”이다. 영어·인도네시아어와 무효/미발급 표시용 문구도 추가했다. 기존 `_intake_mail`이 같은 action의 번역된 문장을 사용한다. 업체 payload에는 문서 식별정보·사실만 넣고 위험도, haram/mushbooh, 판정·권고를 넣지 않는다. 인증서의 기존 제품 연결은 유효성 판정과 구분하여 유지한다.

   코드: [접수점검](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:610), [메일](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:701), [3개 언어 문구](/Users/dany/glhac-wt-preassess-ed/app/static/preassess/i18n.json).

3. **품목제조보고서.** 기존 `material_list`는 업체 전체 원재료 목록, `coa_msds`는 개별 원료·제품의 성분/성적 근거이므로 **`coa_msds`를 선택했다.** 신규 doc_type이나 DB 스키마는 추가하지 않았다. 각 페이지의 첫 12개 비어 있지 않은 줄에서 공백을 허용한 제목을 확인한다. 본문 중간의 단순 언급, “첨부서류: 품목제조보고서” 같은 참조는 제목으로 취급하지 않는다.

   원재료명·성분명 표의 번호 행을 성분 후보로 추출하며 원문 행·위치를 `_manufacturing_report`에 보존한다. 대괄호 안의 성분 설명과 내부 함량을 유지하고 영양성분·포장·용도 행은 원재료 행으로 읽지 않는다. 끊긴 행은 검토 근거로 남긴다. 공급사 제품명은 자사 제품으로 등록하지 않고 해당 원료의 성분 근거에 보존한다. 자사 제품은 보고서 본문의 제조업체명과 신청 업체명이 일치할 때만 전용판 제품 목록 보조 근거로 인정한다. 게피르 보고서는 이 조건을 충족한다.

   가공소금·사과식초 PDF는 인쇄 머리글만 native text로 있고 본문은 이미지였다. 기존 `20자 미만이면 OCR` 조건으로는 본문을 읽지 않았다. **파일명에 품목제조보고서가 있는 PDF에 한정해**, 이미지가 있고 native text가 200자 미만인 페이지도 기존 OCR 경로에 보내며 페이지 경계를 보존한다. 일반 PDF의 OCR 조건은 그대로다. 우유는 회전된 스캔이므로 실제 재처리 결과는 운영 OCR의 방향 인식에도 의존한다.

   사과식초 파일은 **갑지 1쪽뿐**이며 “원재료는 뒤쪽에 기재”되어 있다. 성분을 만들어 넣지 않았다. `MANUFACTURING_COMPOSITION_UNREAD`를 담당자 근거에 남겨 뒷면·별지 확인이 필요함을 표시한다.

   코드: [제목·표·소유업체 확인](/Users/dany/glhac-wt-preassess-ed/app/manufacturing_report.py:8), [분류·구조 추출](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3626), [전용판 제품 근거](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:577).

4. **BPJPH 형식.** 기존 추출은 라벨 뒤 줄바꿈과 인니어·영어 이중 라벨을 제대로 처리하지 못했다. 또 발급기관 라벨의 `diterbitkan oleh`가 전자서명기관 설명을 잡는 경우가 있었다. 이제 Nomor Sertifikat/Certificate Number/Nomor 뒤의 `ID + 17자리`를 추출하고 본문의 BPJPH 정식 명칭도 인식한다. 라벨·번호 사이 줄바꿈과 번호 뒤에 붙은 아랍어를 허용하며 숫자 길이 초과·부족은 허용하지 않는다.

   원문에 해당 번호와 BPJPH/정식 기관명이 있고, 만료 라벨이 없으며, OCR 실패·절단·부분 분석·무효 표시가 없을 때만 `expiry_date`를 필수 누락 항목에서 제외한다. `CERT_EXPIRY_UNKNOWN` 대신 `_certificate_validity`와 담당자 초안의 **`CERT_NO_EXPIRY_BPJPH` / “유효기간 없음 형식(BPJPH)”**을 남긴다. 이 근거 자체는 비차단 정보이며 업체 action/메일에는 들어가지 않는다. 만료 라벨이 비어 있거나 날짜가 판독 불가인 경우는 계속 미확인이다. 실제 만료일·무효·AI_ERROR·다른 검증 문제는 유지한다.

   이는 자동 유효 판정이나 원재료 할랄 승격이 아니다. `cert_verify.verify/promotes`, Nama Produk 제품 연결 알고리즘은 바꾸지 않았다. 자료의 OLIGO-HA 연결은 전후 모두 `Oligo-HA` 행에 연결된 상태다. 법적 배경은 성분/공정 변경 여부에 조건이 있는 [BPJPH 공개 PP 42/2024 제88조(2)](https://cmsbl.halal.go.id/uploads/Salinan_PP_Nomor_42_Tahun_2024_tentang_Bidang_Penyelenggaraan_Jaminan_Produk_Halal_ce371e0e1e.pdf#page=34)와 대조했으며, 문구도 무조건 영구 유효라는 표현을 쓰지 않았다.

   코드: [형식 확인](/Users/dany/glhac-wt-preassess-ed/app/intake.py:3018), [만료 사유 판정](/Users/dany/glhac-wt-preassess-ed/app/cert_verify.py:63), [담당자 정보 근거](/Users/dany/glhac-wt-preassess-ed/app/routers/preassess_edition.py:489).

**AI_ERROR 조사 결과와 확인 한계**

제공된 운영 `admin_view.json`에서 같은 밀락골드 파일의 첫 문서 `c1190509b4cd4b3ea0b6f6182f56c9ba`에는 LOW_CONFIDENCE/FIELDS_MISSING/CERT_EXPIRY_UNKNOWN/VERIFY_WARN가 있고, 중복 문서 `c1a6d2fe7e98476597ade4d1308f5b54`에만 AI_ERROR가 추가되어 있다. 같은 원본의 날짜 인식 결함과 모델 호출 실패는 구분해야 한다.

코드상 AI_ERROR의 직접 조건은 저장된 `fields._llm_error`다. 모델의 오류 응답, 잘못된 응답 형식(BAD_RESPONSE), 호출 예외가 추출 결과의 `llm_error`를 거쳐 저장 경계에서 이 필드에 보존된다. 날짜 null이나 정규식 실패 자체는 AI_ERROR를 생성하지 않는다. 제공된 admin view에는 이 상세 필드가 없고, 저장된 raw 응답·업로드 로그에도 모델 오류 원문이 없어 **운영 실패가 timeout/응답 형식/API 오류 중 무엇이었는지는 확정할 수 없다.** 날짜 미판독의 코드 원인은 위 1번으로 확인했다. 추가 원인 확정에는 해당 운영 문서의 `_llm_error` 또는 당시 서버 로그가 필요하다.

회귀 테스트는 AI 값 누락·원문 밖 값·기존 `_field_meta` 경로를 재현했다. 또한 TIMEOUT/BAD_RESPONSE 신호가 있는 경우 만료일을 복구해도 오류를 지우지 않고 `AI_ERROR`와 `CERT_EXPIRED`를 함께 남기는 것을 확인했다.

**두 패키지 before/after 재생**

[재현 스크립트](/private/tmp/pe-round3/reproduce.py)는 기존 `/private/tmp/pe-round2/reproduce.py`를 재사용·확장했다. before는 `d6b05e7`의 전체 코드 스냅샷, after는 현재 작업 트리다. 날짜는 `2026-12-11`로 고정했다. 원본 해시·PDF 텍스트/렌더 OCR·XLSX 구조와 제공 운영 JSON의 기존 후보를 읽어 격리 SQLite에서 초안·접수점검·메일 본문을 생성한다. AI 재호출이나 운영 전체 파이프라인 재실행은 아니다.

before/after에는 동일한 입력 텍스트를 사용했다. 이전 재현 캐시의 우유는 회전 때문에 오독되었고, 가공소금·사과식초는 인쇄 머리글만 있었으므로 대상 페이지를 다시 렌더·OCR했다. 우유는 90도 회전 후 OCR했고, 가공소금 3쪽의 두 성분 행은 이미지를 대조해 전사했다. [입력 텍스트 출처 기록](/private/tmp/pe-round3/text-provenance.json)에 원본 경로·해시·방법을 남겼다. 이 보정은 **재현 입력의 판독 단계**이며 운영 OCR까지 같은 결과를 보장한다는 뜻은 아니다. 원본은 수정하지 않았다.

```bash
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round3/reproduce.py before
/Users/dany/glhac-wt-bizparse/.venv/bin/python /private/tmp/pe-round3/reproduce.py after
```

| 인증서(고유 파일) | 로컬 before 번호 / 만료일 / 발급처 | 로컬 after 번호 / 만료일 / 발급처 | 사유 변화 |
|---|---|---|---|
| 아미라 밀락골드 | PR-KH/QR260720144457 / null / null | PR-KH/QR260720144457 / 2026-09-28 / HFA | LOW_CONFIDENCE·FIELDS_MISSING·CERT_EXPIRY_UNKNOWN → CERT_EXPIRED |
| 아미라 유산균 | NL105 / 2021-08-31 / MUI | NL10510500430 / 2021-08-31 / MUI | CERT_EXPIRED 유지, 갱신 요청에 추가 |
| 질경이 OLIGO-HA | null / null / Balai Sertifikasi Elektronik, BSSN | ID00410028587300925 / null / BPJPH | LOW_CONFIDENCE·FIELDS_MISSING·CERT_EXPIRY_UNKNOWN·VERIFY_WARN → 담당자 CERT_NO_EXPIRY_BPJPH 정보 |

운영 자료와 로컬 fallback 차이: 사용자가 제공한 운영 밀락골드 issuer는 HFA, 유산균 번호는 NL10510500430이다. 위 before의 발급처·번호 차이는 AI를 호출하지 않은 규칙 재생 결과다. 유산균의 실제 문서에는 Halal Quality Control이 있으나 기존 로컬 발급처 규칙은 표준 참조의 MUI를 선택한다. 이 작업에서 그 별도 발급처 추론 문제까지 변경하지 않았다. 재생에 운영 `_llm_error` 원문을 임의로 만들어 주입하지 않았으므로, 로컬 AI_ERROR 감소를 이번 수정 성과로 집계하지 않았다.

| 집계(대표 문서 기준) | 질경이 before → after | 아미라 before → after |
|---|---:|---:|
| 업로드 문서 / 집계 문서 | 44 / 39 → 동일 | 82 / 52 → 동일 |
| 인증서 수 | 1 → 1 | 2 → 2 |
| 인증서 번호 판독 수 | 0 → 1 | 2 → 2(유산균 완전한 번호 복구) |
| 만료일 판독 수 | 0 → 0(BPJPH 형식 확인) | 1 → 2 |
| CERT_EXPIRED | 0 → 0 | 1 → 2 |
| CERT_EXPIRY_UNKNOWN | 1 → 0 | 1 → 0 |
| CERT_NO_EXPIRY_BPJPH 정보 근거 | 0 → 1 | 0 → 0 |
| 업체 actions 총수 | 5 → 5 | 1 → 2 |
| 갱신 action / 포함된 인증서 수 | 0 / 0 → 동일 | 0 / 0 → 1 / 2 |
| 품목제조보고서 인식(coa_msds) | 해당 없음 | 1 / 4 → 4 / 4 |
| 품목제조보고서 성분 후보 | 해당 없음 | 0 → 8 |
| 원재료 표시 행 | 72 → 72 | 17 → 25 |
| 위험 키워드 표시 건수 | 21 → 21 | 19 → 17 |
| 최종 초안 권고 | supplement → supplement | supplement → supplement |

아미라 갱신 action에는 밀락골드와 유산균의 파일명·완전한 인증번호가 모두 있다. 동일 파일의 두 업로드는 요청에서 중복되지 않는다. 3개 언어 메일 파일에서도 같은 요청 문장을 확인했다. 실제 무효 할랄인증서는 두 패키지에 없으므로 무효/미발급과 중복 제거는 합성 문서 테스트로 검증했다. 기존의 다른 문서에 대한 CERT_NOT_VALID 담당자 근거는 유지한다.

| 아미라 품목제조보고서 | 제공 운영 유형 | 로컬 before → after | after 성분 후보 / 제품 근거 |
|---|---|---|---|
| 우유 | other | other → coa_msds | 원유의 성분·원산 표기 1행. 공급사 자료로 유지 |
| 가공소금 | other | coa_msds → coa_msds | 재제소금[천일염(호주산)100%], 정제염(중국산) 2행. 품목보고서 제목·표 근거 추가 |
| 사과식초(갑) | other | other → coa_msds | 0행. 원재료 기재 뒷면 없음 → MANUFACTURING_COMPOSITION_UNREAD |
| 게피르 | product_list | product_list → coa_msds | 우유·밀락골드·전분·유산균·소르빈산칼륨의 원문 표기 5행, 자사 제품 목록 보조 근거 인정 |

콜레스테롤 위험 표시 2건은 사라진 근거가 아니다. 우유의 `8 |콜레스테롤 15 09`, 게피르의 `콜레스테롤 5.7 mg`는 영양성분 표이며, 전후 모두 `context_exclusions`에 `nutrition_label`과 파일명·원문 문장이 남는다. before의 LLM 입력 절단 표지가 구조 추출 후 불필요해지면서 중복된 `evidence_unavailable` 위험 표시만 해소됐다. 두 건 외 기존 위험 항목의 파일명/이름 쌍은 모두 유지됐다. 질경이 OLIGO-HA는 전후 모두 BPJPH 번호와 원문 제품명 `Oligo-HA`에 연결된다.

결과 파일: [질경이 before](/private/tmp/pe-round3/jil-before.json), [질경이 after](/private/tmp/pe-round3/jil-after.json), [아미라 before](/private/tmp/pe-round3/amira-before.json), [아미라 after](/private/tmp/pe-round3/amira-after.json). 인증서 필드·메타데이터·문서별 사유는 [질경이 필드](/private/tmp/pe-round3/jil-after-document-facts.json), [아미라 필드](/private/tmp/pe-round3/amira-after-document-facts.json)에 있다. 메일 본문은 [한국어](/private/tmp/pe-round3/amira-after-mail-ko.txt), [영어](/private/tmp/pe-round3/amira-after-mail-en.txt), [인도네시아어](/private/tmp/pe-round3/amira-after-mail-id.txt)로 저장했다.

**메인 OFF 대조와 테스트**

공용 변경은 할랄인증서 보조 추출/근거 검증·BPJPH 형식 판정과 품목제조보고서 분류/성분 추출/해당 PDF의 OCR 조건에 한정했다. 갱신 action·메일·자사 제품 보조 근거·담당자 정보 근거는 전용판 모듈에 있다. 인증서 제품 연결·할랄 승격 로직은 변경하지 않았다.

`1c99df6`, `d6b05e7`, 현재 트리를 서로 다른 프로세스로 읽은 [메인 OFF 대조 스크립트](/private/tmp/pe-round3/compare_main.py)의 11개 시나리오 중 기존 숫자 만료일/만료/미판독/무효 인증서, 품질인증서 숫자·영문 날짜, 공정도, 사업자등록증 **8개 결과가 동일**했다. 명시 변경 대상인 영문 월의 할랄 만료일·BPJPH·품목제조보고서 **3개만 의도한 차이**가 있었다. 비교 결과에는 유형·신뢰도·비예약 필드·누락 필드·문제 사유 코드를 포함한다. 결과: [1c99df6](/private/tmp/pe-round3/main-origin.json), [d6b05e7](/private/tmp/pe-round3/main-before.json), [현재](/private/tmp/pe-round3/main-after.json). 모든 메인 동작에 대한 전수 비교를 의미하지 않는다.

새 [3차 회귀 테스트](/Users/dany/glhac-wt-preassess-ed/tests/test_preassess_round3.py)는 날짜 언어/형식·라벨 근접성·잘못된 날짜·AI 응답 보조 추출·원문 근거·오류 보존, BPJPH 형식 부정 사례·비승격·제품 연결, 3개 언어 갱신 action/메일, 공급사/자사 보고서·성분 표·갑지 누락·제한된 OCR 조건·메인 OFF 대조를 검사한다.

| 실행 범위 | 결과 |
|---|---|
| test_preassess_round3.py + test_cert_verify.py + test_material_certificate_mentions.py + test_doc_intake_integrity.py + test_preassess_round2.py | 278 passed |
| 기존 test_ai_r3_intake.py를 포함한 관련 5개 파일 실행 | 361 passed, 3 failed — 아래 기존 실패 |
| test_preassess_round3.py(당시 50건) + test_doc_write_service.py | 233 passed, 1 failed — 아래 기존 실패 |
| test_preassess_edition.py -k 'intake or certificate or receipt or legacy_notification' | 44 passed, 2 failed, 311 deselected — 아래 기존 실패 |
| 마지막 제목 줄바꿈·표 경계 보강 검증 | 2 passed ([로그](/private/tmp/pe-round3/title-boundary.log)) |
| git diff --check | 통과 |

기존 실패 6건은 **수정 전 d6b05e7 스냅샷에서도 동일하게 재현**했다. 요청 밖 코드를 고치거나 테스트 기대값을 완화하지 않았다.

- `test_legacy_zero_pass_uses_document_metadata`의 3개 파라미터: 원문 없는 측정값을 그대로 저장하길 기대하지만 기존 2차 저장 가드가 null로 처리한다. [기준 HEAD 재현 로그](/private/tmp/pe-round3/baseline-known-failures.log).
- `test_all_document_writes_go_through_service`: 기존 `app/main.py:7041`의 문서 필드 직접 대입을 소스 감사가 지적한다. 이 파일은 이번 수정에 포함되지 않는다. [기준 HEAD 재현 로그](/private/tmp/pe-round3/baseline-write-audit.log).
- `test_existing_pending_certificate_gets_suspect_without_duplicate`의 2개 파라미터: 실제 문서 목록에 없는 `another-document` 후보를 표시하길 기대하지만 기존 문서 집계 필터가 제외한다. [기준 HEAD 재현 로그](/private/tmp/pe-round3/baseline-edition-failures.log).

최종 핵심 테스트 로그는 [final-targeted.log](/private/tmp/pe-round3/final-targeted.log)에 있다. 운영의 이미 저장된 추출값에는 코드 변경만으로 날짜·유형이 소급 저장되지 않으므로, 적용 후 해당 문서는 기존 재처리 경로로 다시 분석해야 한다. 운영 AI_ERROR의 세부 원인은 자료 부족으로 미확정이며, 회전 스캔·갑지 누락 같은 원본 판독 제약은 위에 별도로 명시했다.
