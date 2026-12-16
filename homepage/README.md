# GL-HAC 홈페이지 (glhac.com)

랜딩 페이지(`index.html`) + 익명 문의 게시판(`board/index.html`). 앱(glhac.co.kr)과
별개의 정적 사이트다. Vite 빌드 산출물(`assets/`)과 인트로 미디어(`intro/`)를 포함한다.

## 인증범위·인증절차 갱신

엑셀의 `인증범위`, `인증절차_단계`, `준비서류` 시트를 수정한 뒤 저장하고,
저장소 루트에서 아래 명령 하나를 실행한다. Python 3와 `openpyxl`이 필요하다.

```bash
python3 homepage/tools/build_pages.py --xlsx "/Users/dany/Downloads/아카이브 3/GLHAC_웹사이트개편_자료_20261214/GLHAC_웹반영_데이터_20261214.xlsx"
```

- 1행 안내문, 2행 헤더를 유지한다. `--dry-run`을 붙이면 저장 없이 검증·개수만 출력한다.
- 생성 파일은 `data/cakupan.json`, `data/prosedur.json`이다. 직접 편집하지 않는다.
  `cakupan/`, `prosedur/` 페이지가 이 파일을 읽는다. 관리자 화면이나 별도 빌드는 없다.
- 공개 열만 사용하고 `현재 사이트`·내부 메모는 제외한다. 절차 내용은 ` | ` 또는
  개행으로 나누며 `[Konfirmasi]`·`[확인`을 포함한 항목 전체를 제외한다.
- 상태 코드는 `ok`·`wip`만 허용한다. 잘못된 값은 저장 전에 오류로 종료한다.
- EN은 엑셀의 영문 범위명과 지정된 영문 배지를 사용하고, 나머지 내용은 ID 원문을 쓴다.
- 흐름도 PNG 3개는 `prosedur/img/`의 원본이다. 엑셀 갱신 명령은 이미지를 변경하지 않는다.
- 상단바·언어 버튼·푸터는 `kegiatan/` 디자인을 따른다. 공통 CSS/JS는
  `assets/certification-pages.*`이며 외부 CDN을 사용하지 않는다. 글꼴은 같은
  `Noto Sans KR`·`Playfair Display` 스택이며, 설치되지 않은 환경은 시스템 대체 글꼴을 사용한다.

생성 규칙 회귀 검사: `python3 -m unittest discover -s homepage/tests -p 'test_build_pages.py'`
로컬 미리보기: `python3 -m http.server 8765 --directory homepage` 실행 후
`http://localhost:8765/cakupan/`, `http://localhost:8765/prosedur/`에서 확인한다.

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
