# 2026-12-16 홈 반영 자료

`home-patch/`는 시스템지원본부 전달본을 기준으로 사용자 추가 지시를 반영한다.
`03_home_i18n.json`을 `homepage/tools/apply_home_i18n.py`에서 읽는다.
2026-12-16 20:45 사용자 결정으로 전달 패키지 12페이지와 메뉴를 전부 공개한다.

적용 결정은 `homepage/README.md`에 기록했다. 필수 문구 `lawBtn`은 `/regulasi/` 상세 링크로 반영하며,
권장 `heroDesc`·`heroConsultBtn`도 추가 지시에 따라 `--include-recommended`로 반영한다.
`01_home_nav.html`의 사전심사 항목도 제거했다. 홈 메뉴와 상세 버튼은
`homepage/index.html`의 외부 DOM 보정 블록에서 연결한다.
