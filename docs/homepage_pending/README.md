# 홈페이지 승인 대기 원본

2026-12-16 전달 패키지 중 `auditor`, `struktur`, `halal-haram`, `ketentuan-logo`,
`biaya`, `regulasi`, `layanan-kontak`, `kegiatan`와 해당 미디어를 보관한다.
이 폴더는 홈페이지 정적 배포 루트 밖이며 서버에 올리지 않는다.

`kegiatan`는 유료 공개 전까지 비공개다. `assets/`와 `img/`는 전달 원본 보관용이며
공개 홈페이지 설정과 별개다. 원본의 `?preview=1`은 공개 승인으로 간주하지 않는다.

승인된 페이지를 `homepage/`에 반영할 때 공개 공통 CSS/JS를 사용하고,
`assets/glhac-sub.js` 및 홈 `glhac-kegiatan-menu`의 `PUBLISHED` 목록에 경로를 추가한다.
링크가 보인다는 사실만으로 아직 복사하지 않은 페이지가 배포되는 것은 아니다.
