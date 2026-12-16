# GL-HAC 홈페이지 (glhac.com)

홈 SPA, 익명 문의 게시판과 전달 패키지 12페이지로 구성된 정적 사이트다.
앱(glhac.co.kr)과 별개이며 Vite 빌드 산출물(`assets/`)과 인트로 미디어(`intro/`)를 포함한다.

## 공개 범위 (2026-12-16 추가 지시 반영)

- 공개: `/`, `/board/`, `/keunggulan/`, `/struktur/`, `/auditor/`, `/kegiatan/`,
  `/halal-haram/`, `/regulasi/`, `/prosedur/`, `/biaya/`, `/ketentuan-logo/`,
  `/cakupan/`, `/layanan-kontak/`, `/berita/`.
- `docs/homepage_pending/`의 페이지와 이미지 37개를 `homepage/`로 이동했다.
  공통 `assets/glhac-sub.css`·`glhac-sub.js`는 `_shared/` 공개본을 사용한다.
  `docs/homepage_pending/`에는 공개 완료 README 한 줄만 남긴다.
- 활동의 KML 카드 2개, 소식의 KML 기사, 비용의 보류 줄을 공개했다.
  `/prosedur/`의 접수처·유효기간·사후심사·보완 기한·포스터 확인 자리표시
  5곳도 보류 속성을 삭제해 공개했다. 모든 페이지의 보류 속성은 0개이며,
  확인 필요 문구 자체는 그대로 표시한다.
- 이전 타임 슬라이드 활동 페이지는 `docs/homepage_disabled/kegiatan/`에 보관한다.
  엑셀 기반 구버전도 `docs/homepage_disabled/excel_pages/`에 유지한다.

## 홈 메뉴·문구 갱신

홈 `glhac-kegiatan-menu`와 공통 JS의 `PUBLISHED`는 12페이지 전체를 포함한다.
`DROPDOWN_ENABLED = true`로 드롭다운·화살표·소식 메뉴를 표시한다.
인증절차는 `/prosedur/`, 서비스는 `/cakupan/`으로 이동하며 상세 버튼 2개도 표시한다.
기존 문의하기 노드와 인증 신청 handoff를 보존한다. 사전심사 메뉴는
`PRE_ASSESSMENT_MENU_ENABLED = false`로 삽입을 끄고 기존 노드도 제거한다.
홈 PC·모바일, 하위 12페이지 헤더와 원본 `01_home_nav.html`에서 모두 제거했다.

전달 원본 `docs/homepage_source/home-patch/03_home_i18n.json`을 기준으로
필수 문구 **19개 × KO/EN/ID**와 권장 `heroDesc`·`heroConsultBtn`
**2개 × KO/EN/ID**를 적용한다. `lawBtn`은 “법령 상세 보기 →”와
EN/ID 문구를 사용하며, `glhac-home-wire`가 비활성 요소를 `/regulasi/` 링크로 바꾼다.
법령 박스 19개 목록은 보존한다. 기본 실행은 필수 문구만 갱신하고,
`--include-recommended`를 주면 권장 문구도 갱신한다. 이후 기본 실행으로
이미 반영된 권장 문구가 이전 문구로 돌아가지는 않는다.

```bash
python3 homepage/tools/apply_home_i18n.py --include-recommended --dry-run
python3 homepage/tools/apply_home_i18n.py --include-recommended
```

새 내용의 SHA-256 앞 8자리로 `assets/index-<hash>.js`를 만들고 `index.html` 참조를
원자적으로 교체한다. 이번 번들은 `index-52c7278a.js`다. 기존 번들은 보존하며,
동일 입력 재실행은 변경을 만들지 않는다. 공통 CSS/JS URL에는 버전 쿼리를 붙여
이전 `/assets` 캐시가 공개 목록을 가리지 않게 한다.

## 물류·포장·프로세스 문의

`/layanan-kontak/`의 `assets/glhac-service-inquiry.js`가 기존 게시판과 같은
`POST https://glhac.co.kr/board/posts`를 사용한다. `window.GLHAC_API_BASE`로
기준 주소를 바꿀 수 있다. 서버 코드는 변경하지 않는다.

요청은 `Content-Type: application/json`이며, `glhac_home_token`이 있으면
기존 게시판과 같은 `Authorization: Bearer <token>` 헤더를 붙인다.
가입 없이 제출할 수 있고 익명 글 비밀번호가 필요하다.

| JSON 필드 | 값 |
| --- | --- |
| `title` | `[물류·포장·프로세스 문의] 회사명` |
| `body` | 분류·회사명·담당자·이메일·전화번호·인증 분야·사업장 수와 위치·취급 품목·문의 내용을 줄바꿈으로 정리 |
| `author_name` | 담당자 이름 |
| `contact` | 전화번호(이메일은 본문에 함께 보관) |
| `password` | 사용자가 입력한 글 비밀번호(6~40자, 연락처 숫자 4자리 연속 사용 금지) |
| `ref` | 현재 URL에서 게시판과 동일한 규칙으로 추출해 대문자로 바꾼 코드, 없으면 `null` |

API에 분류 필드가 없어 제목 접두어를 사용한다. 기존 게시판에 개인정보 동의
체크가 없으므로 새 동의 필드를 추가하지 않는다. 접수 성공 시 `post_no` 또는
`post_id`를 표시하고, 게시판이 읽는 `glhac_my_posts`에 번호·제목·날짜만 남긴다.
비밀번호와 연락처는 브라우저 저장소에 보관하지 않는다.
성공·실패·진행 안내는 KO/EN/ID로 표시한다. 실패 시 양식 입력을 유지하고,
응답을 확인하지 못하면 중복 접수 전에 게시판 확인을 안내한다.

## 로컬 검증

```bash
python3 -m unittest discover -s homepage/tests -p 'test_home_publish.py'
# jsdom이 별도 위치에 설치됐다면 NODE_PATH를 지정한다.
NODE_PATH=/private/tmp/kegiatan-qa/node_modules node --test homepage/tests/test_home_menu.cjs homepage/tests/test_service_inquiry.cjs
```

공개 검사는 12페이지·이미지·번역·링크·보류 0개·권장 6개 번역·번들 해시를 확인한다.
DOM 검사는 언어 전환·SPA 재렌더링·키보드 메뉴·사전심사 메뉴 0개·문의·ref·인계를 확인하며,
하위 12페이지의 PC·모바일 메뉴도 KO/EN/ID 언어 전환 후 검사한다.
폼 검사는 fetch를 모의 처리해 게시판 JSON 계약과 성공·실패·중복 제출을 검증한다.
실제 문의를 등록하지 않는다.

브라우저 확인은 사용자가 수행한다. 수동 점검 도구의 기대값도 새 공개 상태에 맞췄다.

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory homepage
# 별도 실행 시 Python Playwright와 Chromium 필요
python3 homepage/tools/check_home_browser.py --url http://127.0.0.1:8765 --screenshots /private/tmp
```

## 배포

nginx 정적 서빙. 서버 경로 `/var/www/glhac-home` (소유 nginx).

```bash
KEY=$HOME/Downloads/SSH_KeyPair-260908134815.pem; HOST=rocky@1.201.116.174
# 이 디렉터리(homepage/) 전체를 배포
rsync -az --exclude 'README.md' --exclude 'tests' --exclude '*.py' \
  -e "ssh -i $KEY -o StrictHostKeyChecking=no" ./ "$HOST":/tmp/glhac-home/
ssh -i "$KEY" -o StrictHostKeyChecking=no "$HOST" \
  'sudo cp -r /var/www/glhac-home /var/www/glhac-home.bak-$(date +%s); \
   sudo rsync -a /tmp/glhac-home/ /var/www/glhac-home/; \
   sudo chown -R nginx:nginx /var/www/glhac-home'
```

재기동 불필요(정적). `nginx` conf: `/etc/nginx/conf.d/glhac-com.conf`.

## 컨설턴트 귀속(?ref) 규칙 — **현재 URL의 ?ref 만**

QR/추천 링크(`glhac.com/?ref=<컨설턴트코드>`)로 들어온 경우에만 귀속이 흐른다.
저장분(sessionStorage/localStorage) 되살림은 하지 않는다 — `?ref` 없이 그냥 방문해
인증신청·문의를 눌렀는데 옛 코드가 붙으면 엉뚱한 컨설턴트로 귀속되기 때문이다.

- `index.html` `urlRef()`: 인증신청(앱) 링크와 문의(`./board/`) 링크에 **현재 URL의
  `?ref` 만** 부착. `ref()`(sessionStorage)는 쓰지 않는다.
- `board/index.html` `REF`: **현재 URL `?ref` 만** 읽는다(sessionStorage 폴백 제거).
- 앱 측(`glhac-ai/app/static/index.html` `glhacRef()`)도 URL 전용 — 세 경로 일관.

흐름:
```
QR → glhac.com/?ref=CODE → 인증신청/문의 링크에 ?ref 유지 → 귀속 O
그냥 방문 glhac.com/     → 링크에 ?ref 없음               → 귀속 X
```

앱 루트 리다이렉트(`/` → `/ui/`)는 쿼리스트링을 보존한다(`glhac-ai/app/main.py`
`_root_redirect`) — 안 그러면 `glhac.co.kr/?ref=CODE`에서 ref가 유실된다.
