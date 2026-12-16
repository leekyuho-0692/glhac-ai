# 홈페이지 승인 대기 원본

2026-12-16 긴급 결정으로 모든 새 페이지를 비공개로 보관한다.
기존 `auditor`, `struktur`, `halal-haram`, `ketentuan-logo`, `biaya`, `regulasi`,
`layanan-kontak`, `kegiatan`에 더해 `keunggulan`, `berita`, `cakupan`, `prosedur`도
`homepage/`에서 이 폴더로 이동했다. 홈 문구 18개 교체는 유지한다.
이 폴더는 홈페이지 정적 배포 루트 밖이며 서버에 올리지 않는다.

- `assets/`와 `img/`: 기존 전달 원본. 그대로 보존한다.
- `_shared/assets/glhac-sub.css`·`glhac-sub.js`: 마지막 공개본의 공통 자산.
  기존 `assets/` 파일과 비교 결과 내용이 달라 별도로 보관했다.
- `_shared/img/prosedur/`: 마지막 공개본의 절차 SVG·PNG 18개.
- 이동한 페이지·자산 24개는 이동 전후 SHA-256이 같으며 대상 경로 충돌이 없었다.

홈은 `DROPDOWN_ENABLED = false`, `PUBLISHED = []`, `KEGIATAN_ENABLED = false`다.
`?preview=1`은 공개 승인으로 간주하지 않는다. 승인 후 해당 페이지와 필요한
`_shared/` 자산을 원래 `homepage/` 경로로 복원하고, 홈 및 복원한 공통 JS의
`PUBLISHED` 목록을 승인 범위에 맞춰 갱신한 뒤 `DROPDOWN_ENABLED`를 켠다.
`_shared/assets/glhac-sub.js`의 기존 공개 목록은 보관 당시 상태이며 공개 승인이 아니다.
