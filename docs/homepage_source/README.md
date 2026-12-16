# 2026-12-16 홈 반영 자료

`home-patch/`는 시스템지원본부 전달본 그대로 보관했다.
`03_home_i18n.json`을 `homepage/tools/apply_home_i18n.py`에서 읽는다.
전달본에 포함된 미공개 메뉴와 권장 문구가 모두 승인된 것은 아니다.

적용 결정은 `homepage/README.md`에 기록했다. 필수 문구 중 `lawBtn`은 예외로 보존하며,
권장 `heroDesc`·`heroConsultBtn`은 반영하지 않는다. 홈 메뉴와 상세 버튼은
`homepage/index.html`의 외부 DOM 보정 블록에서 연결한다.
