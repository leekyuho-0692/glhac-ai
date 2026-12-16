# 이전 엑셀 기반 인증범위·인증절차 보관본

2026-12-16: 인증범위·절차는 이제 수작업 3개 국어 페이지다.
여기 있는 파일은 현재 `homepage/`에서 사용하지 않으며 배포하지 않는다.

이동 당시 경로 구조와 파일 내용을 그대로 보존했다.

- `data/cakupan.json`, `data/prosedur.json`
- `assets/certification-pages.css`, `assets/certification-pages.js`
- `cakupan/index.html`, `prosedur/index.html`, `prosedur/img/*` (원본 PNG 3개)
- `tools/build_pages.py`, `tests/test_build_pages.py`

보관본 생성 규칙 검사는 `python3 -m unittest discover -s
docs/homepage_disabled/excel_pages/tests -p 'test_build_pages.py'`로 실행한다.
생성기 기본 출력 경로도 이 보관 폴더를 기준으로 계산된다. 활성 홈페이지로 되돌리지 않는다.
