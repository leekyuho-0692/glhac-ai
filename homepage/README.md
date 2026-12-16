# GL-HAC 홈페이지 (glhac.com)

랜딩 페이지(`index.html`) + 익명 문의 게시판(`board/index.html`)으로 구성된
정적 사이트다. 앱(glhac.co.kr)과 별개이며, Vite 빌드 산출물(`assets/`)과
인트로 미디어(`intro/`)를 포함한다.

## 공개 범위와 수작업 페이지 (2026-12-16)

**긴급 결정: 새 메뉴와 새 페이지는 전부 비공개이며 홈 문구 18개 교체는 유지한다.**

- 공개: `/`, `/board/`.
- 승인 대기: `keunggulan`, `berita`, `cakupan`, `prosedur`, `auditor`, `struktur`,
  `halal-haram`, `ketentuan-logo`, `biaya`, `regulasi`, `layanan-kontak`, `kegiatan`.
  원본은 `../docs/homepage_pending/<page>/`에
  보관한다. `homepage/`나 서버 정적 루트에 복사하지 않는다.
- 홈이 사용하지 않는 공통 `glhac-sub.css`·`glhac-sub.js`는
  `../docs/homepage_pending/_shared/assets/`, 절차 SVG·PNG 18개는
  `../docs/homepage_pending/_shared/img/prosedur/`로 이동했다.
  기존 `docs/homepage_pending/assets/`의 전달 원본은 내용이 달라 그대로 보존했다.
- 홈 `glhac-kegiatan-menu`는 `DROPDOWN_ENABLED = false`, `PUBLISHED = []`,
  `KEGIATAN_ENABLED = false` 상태다. 소식·하위 메뉴를 만들지 않으며 원래
  `#about`, `#halal`, `#process`, `#services`, `#contact` 앵커를 사용한다.
- `process_more`·`scope_more` 상세 버튼은 만들지 않는다. 기존 노드가 있으면
  `hidden`으로 숨기고 `href`를 제거한다. `?preview=1`로도 공개되지 않는다.
- 재공개는 별도 승인 후 페이지·전용 자산을 복원하고 공개 목록을 갱신한 다음
  `DROPDOWN_ENABLED`를 켠다. `_shared/assets/glhac-sub.js`는 이동 당시의
  공개 목록을 가진 보관본이므로 복원할 때 새 승인 범위에 맞춰 함께 갱신한다.
- 사용하지 않는 엑셀 데이터·렌더러·생성기·이미지·기존 페이지·검사는
  `../docs/homepage_disabled/excel_pages/`에 원본 그대로 이동 보관했다. 삭제하지 않았다.

## 홈 메뉴·문구 갱신

소스가 없는 홈 SPA의 메뉴는 기존 `glhac-kegiatan-menu` 블록에서 DOM을 보정한다.
`MutationObserver`와 `data-` 표식으로 중복을 방지하며 언어 전환도 반영한다.
`glhac-home-nav` 스타일은 비활성 상태에서 드롭다운·토글을 숨기며 모바일 메뉴와
키보드 포커스 표시를 유지한다.
원래 문의하기 노드와 `glhac-home-wire` 인계 코드를 유지한다. 사전심사는
`https://pre.glhac.co.kr/`로 직접 이동하며 인증 인계 대상으로 처리하지 않는다.

전달 원본 `home-patch/`는 `../docs/homepage_source/home-patch/`에 보관한다.
이 JSON을 기준으로 필수 문구 **18개 × KO/EN/ID**를 적용했다.
새 메뉴·상세 버튼의 번역 문자열은 남아 있으나 노출은 위 플래그로 차단한다.
`lawBtn`, 권장 `heroDesc`·`heroConsultBtn`은 보존한다.

```bash
python3 homepage/tools/apply_home_i18n.py --dry-run
python3 homepage/tools/apply_home_i18n.py
```

새 내용의 SHA-256 앞 8자리로 `assets/index-<hash>.js`를 만들고 `index.html` 참조를
원자적으로 교체한다. 기존 번들은 덮어쓰거나 삭제하지 않는다. 같은 입력으로 재실행해도
변경이 없으며 `/assets`의 1년 immutable 캐시와 충돌하지 않는다. 법령 박스는 기존
`tools/apply_laws.py`로 갱신할 수 있다.

## 로컬 검증

```bash
python3 -m unittest discover -s homepage/tests -p 'test_home_publish.py'
# Node.js와 jsdom이 설치된 환경. 별도 위치에 설치했다면 NODE_PATH로 지정한다.
node --test homepage/tests/test_home_menu.cjs
```

공개 테스트는 모든 새 페이지·자산의 보관 위치, 홈/게시판 링크와 자산,
빈 공개 목록, 번들 문구 18개를 확인한다. DOM 테스트는 브라우저나 네트워크 없이
언어 전환 후 드롭다운·새 페이지 링크 0개, 기존 앵커, 사전심사·문의·ref·인계를 확인한다.

브라우저 확인용 도구도 현재 비공개 상태에 맞춰 두었다. 필요 시 별도로 실행한다.

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory homepage
# 다른 터미널에서 실행 (Python Playwright와 Chromium 필요)
python3 homepage/tools/check_home_browser.py --url http://127.0.0.1:8765 --screenshots /private/tmp
```

브라우저 검사는 홈 × 1366/390 × KO/EN/ID, 콘솔/HTTP 오류,
새 페이지 링크 0개, 평면 메뉴, 언어 유지, 현재 URL의 ref, 사전심사 및 인증 인계를 확인한다.
스크린샷은 지정 폴더의 `home1216_*.png`에 저장한다.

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
